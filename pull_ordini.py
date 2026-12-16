import sys
import os
import requests

# Imposta automaticamente la cartella di lavoro corrente sul percorso dello script
CARTELLA_PROGETTO = os.path.dirname(os.path.abspath(__file__))
os.chdir(CARTELLA_PROGETTO)
if CARTELLA_PROGETTO not in sys.path:
    sys.path.append(CARTELLA_PROGETTO)

from app import app
from database.models import db, Articolo, VarianteArticolo, Vendita, DettaglioVendita
import stratoos


def risolvi_variante_da_stratoos(product_id, product_child_id, token):
    """Recupera EAN o Reference da Stratoos per individuare la variante nel DB locale."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    # 1. Se è una variante figlia
    if product_child_id and product_id:
        children = stratoos._ottieni_children_prodotto(product_id, headers)
        for ch in children:
            if ch.get("id") == int(product_child_id):
                ean = ch.get("ean13")
                ref = ch.get("reference")
                if ean:
                    v = VarianteArticolo.query.filter_by(
                        barcode=str(ean).strip()
                    ).first()
                    if v:
                        return v
                if ref and "-" in str(ref):
                    parti = str(ref).strip().split("-")
                    taglia = parti[-1].strip()
                    # Prova prima modello senza ultimi 2 pezzi (MODELLO-COLORE-TAGLIA)
                    if len(parti) >= 3:
                        mod_3 = "-".join(parti[:-2]).strip()
                        colore = parti[-2].strip()
                        art = Articolo.query.filter_by(codice_modello=mod_3).first()
                        if art:
                            v = VarianteArticolo.query.filter(
                                VarianteArticolo.articolo_id == art.id,
                                VarianteArticolo.taglia_numero == taglia,
                                db.func.lower(VarianteArticolo.colore)
                                == colore.lower(),
                            ).first()
                            if v:
                                return v
                    # Altrimenti prova MODELLO-TAGLIA
                    mod_2 = "-".join(parti[:-1]).strip()
                    art = Articolo.query.filter_by(codice_modello=mod_2).first()
                    if art:
                        v = VarianteArticolo.query.filter(
                            VarianteArticolo.articolo_id == art.id,
                            VarianteArticolo.taglia_numero == taglia,
                        ).first()
                        if v:
                            return v

    # 2. Se è un prodotto senza varianti figlie
    if product_id:
        url_parent = (
            f"{stratoos.BASE_URL}/syncs/{stratoos.SYNC_ID}/products/{product_id}"
        )
        try:
            res = requests.get(url_parent, headers=headers, timeout=10)
            if res.status_code == 200:
                p_data = res.json().get("data", {})
                ean = p_data.get("ean13")
                ref = p_data.get("reference")
                if ean:
                    v = VarianteArticolo.query.filter_by(
                        barcode=str(ean).strip()
                    ).first()
                    if v:
                        return v
                if ref:
                    art = Articolo.query.filter_by(
                        codice_modello=str(ref).strip()
                    ).first()
                    if art and art.varianti:
                        return art.varianti[0]
        except Exception as e:
            print(f"⚠️ Errore risoluzione prodotto padre: {e}")

    return None


def _scarica_tutti_gli_ordini(headers):
    """Scarica tutte le pagine degli ordini presenti su Stratoos."""
    tutti = []
    page = 1
    params = [
        ("fields[]", "id"),
        ("fields[]", "reference"),
        ("fields[]", "status"),
        ("fields[]", "created_at"),
        ("fields[]", "rows"),
        ("fields[]", "customer"),
    ]
    while True:
        try:
            url = f"{stratoos.BASE_URL}/syncs/{stratoos.SYNC_ID}/orders?page={page}"
            res = requests.get(url, headers=headers, params=params, timeout=15)
            if res.status_code != 200:
                print(f"ℹ️ Errore consultazione ordini (HTTP {res.status_code}).")
                break
            js = res.json()
            dati = js.get("data", [])
            if not dati:
                break
            tutti.extend(dati)
            if not js.get("links", {}).get("next"):
                break
            page += 1
        except Exception as e:
            print(f"❌ Errore di connessione a Stratoos: {e}")
            break
    return tutti


def controlla_nuovi_ordini_web():
    """Controlla gli ordini web su Stratoos e aggiorna il DB locale."""
    print("🔄 Avvio controllo ordini online...")

    token = stratoos.ottieni_access_token()
    if not token:
        print("❌ Impossibile autenticarsi su Stratoos.")
        return

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    ordini = _scarica_tutti_gli_ordini(headers)

    if not ordini:
        print("✅ Nessun nuovo ordine presente su Stratoos.")
        return

    nuovi_importati = 0

    with app.app_context():
        for ordine in ordini:
            ordine_id = ordine.get("id")
            ordine_ref = ordine.get("reference") or f"ID-{ordine_id}"
            stato = str(ordine.get("status") or "").strip().lower()

            # Ignora eventuali ordini annullati o rimborsati
            if any(
                k in stato for k in ["cancel", "annull", "refund", "rimbors", "error"]
            ):
                continue

            marcatura_ordine = f"Web Stratoos #{ordine_id} (Ref: {ordine_ref})"

            # Controllo anti-duplicazione
            gia_registrato = Vendita.query.filter(
                Vendita.riferimento_ordine.like(f"Web Stratoos #{ordine_id}%")
            ).first()

            if gia_registrato:
                continue

            righe = ordine.get("rows", [])
            if not righe:
                continue

            totale_incassato = 0.0
            totale_guadagnato = 0.0
            dettagli_da_salvare = []
            varianti_da_riallineare = []

            for row in righe:
                qta = int(row.get("quantity") or 1)
                product_id = row.get("product_id")
                product_child_id = row.get("product_child_id")

                variante = risolvi_variante_da_stratoos(
                    product_id, product_child_id, token
                )

                if variante:
                    articolo = variante.articolo
                    prezzo_unitario = float(
                        row.get("price") or articolo.prezzo_listino or 0.0
                    )
                    costo_acquisto = float(articolo.prezzo_acquisto or 0.0)

                    # Decrementa magazzino locale per la quantità venduta
                    variante.giacenza = max(0, variante.giacenza - qta)
                    varianti_da_riallineare.append(
                        (variante.barcode, articolo.codice_modello, variante.giacenza)
                    )

                    subtotale = prezzo_unitario * qta
                    totale_incassato += subtotale
                    totale_guadagnato += (prezzo_unitario - costo_acquisto) * qta

                    dettaglio = DettaglioVendita(
                        variante_id=variante.id,
                        quantita=qta,
                        prezzo_singolo_venduto=prezzo_unitario,
                    )
                    dettagli_da_salvare.append(dettaglio)
                else:
                    print(
                        f"   ⚠️ Variante non trovata nel gestionale: ProdID={product_id}, ChildID={product_child_id}"
                    )

            if dettagli_da_salvare:
                nuova_vendita = Vendita(
                    importo_totale_incassato=totale_incassato,
                    importo_totale_guadagnato=totale_guadagnato,
                    canale="Ecommerce",
                    riferimento_ordine=marcatura_ordine,
                    dettagli=dettagli_da_salvare,
                )
                db.session.add(nuova_vendita)
                db.session.commit()
                nuovi_importati += 1
                print(
                    f"🎉 Ordine Web #{ordine_id} (Ref: {ordine_ref}) registrato nel DB locale!"
                )

                for bc, cod_mod, nuova_qta in varianti_da_riallineare:
                    stratoos._invia_o_aggiorna_stock(
                        product_id, product_child_id, nuova_qta, headers
                    )

    if nuovi_importati == 0:
        print("✅ Controllo completato: nessun nuovo ordine da importare.")
    else:
        print(f"✅ Importati {nuovi_importati} nuovi ordini dall'e-commerce.")


if __name__ == "__main__":
    controlla_nuovi_ordini_web()
