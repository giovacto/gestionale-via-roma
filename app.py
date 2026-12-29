import os
import re
import random
import threading
import calendar
from datetime import datetime, date, timedelta
from functools import wraps
from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    jsonify,
    session,
)
from sqlalchemy import func, text

# Import modelli database
from database.models import (
    db,
    Fornitore,
    Articolo,
    VarianteArticolo,
    Vendita,
    DettaglioVendita,
    Scadenza,
)

# Import integrazione Stratoos (Aggiornata)
from stratoos import (
    aggiorna_giacenza_stratoos,
    sincronizza_brand_stratoos,
    aggiorna_prezzo_stratoos,
)

app = Flask(__name__)
app.config["SECRET_KEY"] = "chiave-segreta-gestionale-via-roma"

basedir = os.path.abspath(os.path.dirname(__file__))
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + os.path.join(
    basedir, "magazzino.db"
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db.init_app(app)


def aggiorna_schema_db():
    """Aggiunge in sicurezza le colonne canale e riferimento_ordine se mancanti."""
    try:
        colonne = [
            row[1]
            for row in db.session.execute(text("PRAGMA table_info(vendita)")).fetchall()
        ]
        if "canale" not in colonne:
            db.session.execute(
                text(
                    "ALTER TABLE vendita ADD COLUMN canale VARCHAR(30) NOT NULL DEFAULT 'Negozio'"
                )
            )
        if "riferimento_ordine" not in colonne:
            db.session.execute(
                text("ALTER TABLE vendita ADD COLUMN riferimento_ordine VARCHAR(100)")
            )
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f"Nota aggiornamento schema DB: {e}")


with app.app_context():
    db.create_all()
    aggiorna_schema_db()


def sincronizza_stratoos_async(barcode, codice_modello, nuova_giacenza):
    """Esegue la sincronizzazione verso Stratoos in background con contesto Flask attivo."""

    def _sync():
        with app.app_context():
            try:
                aggiorna_giacenza_stratoos(
                    barcode=barcode,
                    codice_modello=codice_modello,
                    nuova_giacenza=nuova_giacenza,
                )
            except Exception as e:
                print(f"Errore sync asincrona Stratoos ({barcode}): {e}")

    thread = threading.Thread(target=_sync, daemon=True)
    thread.start()


def sincronizza_brand_async(nome_brand):
    """Invia immediatamente il nuovo marchio a Stratoos in background."""

    def _sync():
        try:
            sincronizza_brand_stratoos(nome_brand)
        except Exception as e:
            print(f"Errore sync brand Stratoos ({nome_brand}): {e}")

    thread = threading.Thread(target=_sync, daemon=True)
    thread.start()


def sincronizza_prezzo_async(codice_modello, nuovo_prezzo):
    """Invia immediatamente il nuovo prezzo a Stratoos in background."""

    def _sync():
        try:
            aggiorna_prezzo_stratoos(
                codice_modello=codice_modello,
                nuovo_prezzo=nuovo_prezzo,
            )
        except Exception as e:
            print(f"Errore sync prezzo Stratoos ({codice_modello}): {e}")

    thread = threading.Thread(target=_sync, daemon=True)
    thread.start()


# -------------------------------------------------------------------
# SISTEMA DI LOGIN
# -------------------------------------------------------------------


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get("logged_in"):
            flash("🔒 Devi effettuare l'accesso per entrare nel gestionale.", "warning")
            return redirect(url_for("login"))
        return f(*args, **kwargs)

    return decorated_function


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")

        if username == "admin" and password == "Loredanalo":
            session["logged_in"] = True
            flash("✅ Accesso effettuato con successo!", "success")
            return redirect(url_for("dashboard"))
        else:
            flash("❌ Credenziali errate. Riprova.", "danger")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("🚪 Disconnessione effettuata con successo.", "info")
    return redirect(url_for("login"))


# -------------------------------------------------------------------
# ROUTE PRINCIPALI E DASHBOARD
# -------------------------------------------------------------------


@app.route("/")
@app.route("/dashboard")
@login_required
def dashboard():
    oggi = date.today()
    settimana_prossima = oggi + timedelta(days=7)

    # Preleva le vendite effettuate nella giornata di oggi
    vendite_oggi = Vendita.query.filter(
        db.func.date(Vendita.data_vendita) == oggi
    ).all()

    totale_incassato = sum(v.importo_totale_incassato or 0.0 for v in vendite_oggi)
    totale_guadagnato = sum(v.importo_totale_guadagnato or 0.0 for v in vendite_oggi)

    pezzi_oggi = 0
    for v in vendite_oggi:
        if hasattr(v, "dettagli") and v.dettagli:
            pezzi_oggi += sum(d.quantita for d in v.dettagli)

    # Conteggio scadenze vive (non pagate)
    scadenze_da_pagare = Scadenza.query.filter_by(pagato=False).all()
    scadenze_attive = len(scadenze_da_pagare)

    # Scadenze critiche per gli avvisi
    scadute = [s for s in scadenze_da_pagare if s.data_scadenza < oggi]
    in_scadenza = [
        s for s in scadenze_da_pagare if oggi <= s.data_scadenza <= settimana_prossima
    ]

    return render_template(
        "dashboard.html",
        totale_incassato=totale_incassato,
        totale_guadagnato=totale_guadagnato,
        totale_pezzi=pezzi_oggi,
        scadenze_attive=scadenze_attive,
        num_scadute=len(scadute),
        num_in_scadenza=len(in_scadenza),
        oggi=oggi,
    )


@app.route("/cassa")
@login_required
def cassa():
    return render_template("cassa.html")


@app.route("/carico", methods=["GET", "POST"])
@login_required
def carico():
    if request.method == "POST":
        codice_modello = request.form.get("codice_modello", "").strip()
        codice_modello = re.sub(r"(\s*\[[^\]]*\])+\s*$", "", codice_modello).strip()
        nome = request.form.get("nome", "").strip()
        fornitore_id = request.form.get("fornitore_id")
        tipologia = request.form.get("tipologia", "").strip()

        prezzo_acquisto = float(request.form.get("prezzo_acquisto") or 0)
        ricarico_percentuale = float(request.form.get("ricarico_percentuale") or 0)
        prezzo_listino = float(request.form.get("prezzo_listino") or 0)

        if not codice_modello or not nome:
            flash("⚠️ Codice Modello e Nome Prodotto sono obbligatori!", "danger")
            return redirect("/carico")

        articolo = Articolo.query.filter(
            func.lower(Articolo.codice_modello) == codice_modello.lower()
        ).first()

        if not articolo:
            articolo = Articolo(
                codice_modello=codice_modello,
                nome=nome,
                fornitore_id=fornitore_id,
                tipologia=tipologia,
                prezzo_acquisto=prezzo_acquisto,
                ricarico_percentuale=ricarico_percentuale,
                prezzo_listino=prezzo_listino,
            )
            db.session.add(articolo)
            db.session.commit()

        colori = request.form.getlist("colore[]")
        taglie_numeri = request.form.getlist("taglia_numero[]")
        giacenze = request.form.getlist("giacenza[]")
        barcodes = request.form.getlist("barcode[]")

        conteggio_inseriti = 0

        for i in range(len(colori)):
            bcode = barcodes[i].strip() if i < len(barcodes) else ""
            num = taglie_numeri[i].strip() if i < len(taglie_numeri) else ""
            col = colori[i].strip() if i < len(colori) else "Nero"
            qta = int(giacenze[i]) if (i < len(giacenze) and giacenze[i]) else 1

            if not num:
                num = "TU"

            if not bcode:
                continue

            variante_esistente = VarianteArticolo.query.filter_by(barcode=bcode).first()

            if variante_esistente:
                variante_esistente.giacenza += qta
                var_target = variante_esistente
            else:
                var_target = VarianteArticolo(
                    articolo_id=articolo.id,
                    barcode=bcode,
                    colore=col,
                    taglia_numero=num,
                    giacenza=qta,
                )
                db.session.add(var_target)

            conteggio_inseriti += qta
            db.session.commit()

            # Sincronizzazione asincrona su Stratoos con app_context
            sincronizza_stratoos_async(
                barcode=var_target.barcode,
                codice_modello=articolo.codice_modello,
                nuova_giacenza=var_target.giacenza,
            )

        flash(f"⚓ Movimentati {conteggio_inseriti} pezzi con successo!", "success")
        return redirect("/carico")

    lista_fornitori = Fornitore.query.order_by(Fornitore.nome.asc()).all()
    return render_template("carico.html", fornitori=lista_fornitori)


# -------------------------------------------------------------------
# ENDPOINT API (AUTOCOMPILAZIONE E VERIFICHE)
# -------------------------------------------------------------------


@app.route("/api/check_modello")
@app.route("/api/check_modello/<path:codice>")
@login_required
def check_modello(codice=None):
    if not codice:
        codice = request.args.get("q", "").strip()
    else:
        codice = codice.strip()
        codice = re.sub(r"(\s*\[[^\]]*\])+\s*$", "", codice).strip()

    if not codice:
        return jsonify({"esiste": False})

    articolo = Articolo.query.filter(
        func.lower(Articolo.codice_modello) == codice.lower()
    ).first()

    if not articolo:
        return jsonify({"esiste": False})

    lista_varianti = []
    for v in articolo.varianti:
        lista_varianti.append(
            {
                "colore": v.colore,
                "taglia_numero": v.taglia_numero,
                "giacenza": v.giacenza,
                "barcode": v.barcode,
            }
        )

    return jsonify(
        {
            "esiste": True,
            "nome": articolo.nome,
            "fornitore_id": articolo.fornitore_id,
            "tipologia": articolo.tipologia,
            "prezzo_acquisto": articolo.prezzo_acquisto,
            "ricarico_percentuale": articolo.ricarico_percentuale,
            "prezzo_listino": articolo.prezzo_listino,
            "varianti": lista_varianti,
        }
    )


@app.route("/api/articolo/<barcode>")
@login_required
def check_barcode(barcode):
    variante = VarianteArticolo.query.filter_by(barcode=barcode.strip()).first()
    if variante:
        articolo = variante.articolo
        brand_nome = articolo.fornitore.nome if articolo.fornitore else "Via Roma"
        return jsonify(
            {
                "esiste": True,
                "id": variante.id,
                "variante_id": variante.id,
                "articolo_id": articolo.id,
                "codice_modello": articolo.codice_modello,
                "nome": articolo.nome,
                "brand": brand_nome,
                "colore": variante.colore,
                "taglia_numero": variante.taglia_numero,
                "prezzo_listino": articolo.prezzo_listino or 0.0,
                "giacenza": variante.giacenza,
                "barcode": variante.barcode,
            }
        )
    return jsonify({"esiste": False}), 404


@app.route("/api/cerca_prodotti_cassa")
@login_required
def cerca_prodotti_cassa():
    query = request.args.get("q", "").strip().lower()
    if len(query) < 2:
        return jsonify([])

    risultati = []
    varianti = (
        VarianteArticolo.query.join(Articolo)
        .outerjoin(Fornitore, Articolo.fornitore_id == Fornitore.id)
        .filter(
            (func.lower(Articolo.nome).like(f"%{query}%"))
            | (func.lower(Articolo.codice_modello).like(f"%{query}%"))
            | (func.lower(VarianteArticolo.colore).like(f"%{query}%"))
            | (func.lower(Fornitore.nome).like(f"%{query}%"))
        )
        .limit(20)
        .all()
    )
    for v in varianti:
        brand_nome = v.articolo.fornitore.nome if v.articolo.fornitore else "Via Roma"
        risultati.append(
            {
                "esiste": True,
                "id": v.id,
                "variante_id": v.id,
                "articolo_id": v.articolo.id,
                "codice_modello": v.articolo.codice_modello,
                "nome": v.articolo.nome,
                "brand": brand_nome,
                "colore": v.colore,
                "taglia_numero": v.taglia_numero,
                "prezzo_listino": v.articolo.prezzo_listino or 0.0,
                "giacenza": v.giacenza,
                "barcode": v.barcode,
            }
        )
    return jsonify(risultati)


@app.route("/api/vendi", methods=["POST"])
@login_required
def API_vendi():
    carrello = request.json
    if not carrello or len(carrello) == 0:
        return jsonify({"success": False, "message": "Carrello vuoto"}), 400

    totale_incassato = 0.0
    totale_guadagnato = 0.0

    nuova_vendita = Vendita(
        data_vendita=datetime.now(),
        importo_totale_incassato=0,
        importo_totale_guadagnato=0,
        canale="Negozio",
    )
    db.session.add(nuova_vendita)
    db.session.flush()

    for item in carrello:
        variante_id = item.get("variante_id")
        prezzo_finale = float(item.get("prezzo_finale", 0))

        variante = VarianteArticolo.query.get(variante_id)
        if not variante:
            continue

        costo_acquisto = variante.articolo.prezzo_acquisto or 0.0
        guadagno_pezzo = prezzo_finale - costo_acquisto

        dettaglio = DettaglioVendita(
            vendita_id=nuova_vendita.id,
            variante_id=variante.id,
            quantita=1,
            prezzo_singolo_venduto=prezzo_finale,
        )
        db.session.add(dettaglio)

        if variante.giacenza > 0:
            variante.giacenza -= 1

        # Sincronizzazione asincrona immediata (ora è protetta da app_context)
        sincronizza_stratoos_async(
            barcode=variante.barcode,
            codice_modello=variante.articolo.codice_modello,
            nuova_giacenza=variante.giacenza,
        )

        totale_incassato += prezzo_finale
        totale_guadagnato += guadagno_pezzo

    nuova_vendita.importo_totale_incassato = totale_incassato
    nuova_vendita.importo_totale_guadagnato = totale_guadagnato

    db.session.commit()

    return jsonify({"success": True, "totale": totale_incassato})


# -------------------------------------------------------------------
# FORNITORI E REPORT
# -------------------------------------------------------------------


@app.route("/fornitori", methods=["GET", "POST"])
@login_required
def fornitori():
    if request.method == "POST":
        nome = request.form.get("nome", "").strip()
        telefono = request.form.get("telefono", "").strip()
        email = request.form.get("email", "").strip()

        if not nome:
            flash("⚠️ Il nome del fornitore è obbligatorio!", "danger")
            return redirect(url_for("fornitori"))

        nuovo_fornitore = Fornitore(nome=nome, telefono=telefono, email=email)
        db.session.add(nuovo_fornitore)
        db.session.commit()

        # Invia subito il brand a Stratoos
        sincronizza_brand_async(nome)

        flash(f"✅ Fornitore '{nome}' aggiunto e sincronizzato su Stratoos!", "success")
        return redirect(url_for("fornitori"))

    lista_fornitori = Fornitore.query.order_by(Fornitore.nome.asc()).all()
    return render_template("fornitori.html", fornitori=lista_fornitori)


@app.route("/fornitori/modifica/<int:id>", methods=["POST"])
@login_required
def modifica_fornitore(id):
    fornitore = Fornitore.query.get_or_404(id)
    fornitore.nome = request.form.get("nome", "").strip()
    fornitore.telefono = request.form.get("telefono", "").strip()
    fornitore.email = request.form.get("email", "").strip()

    db.session.commit()

    # Aggiorna/Verifica il brand su Stratoos
    sincronizza_brand_async(fornitore.nome)

    flash(f"✏️ Fornitore '{fornitore.nome}' aggiornato con successo!", "success")
    return redirect(url_for("fornitori"))


@app.route("/fornitori/elimina/<int:id>", methods=["POST"])
@login_required
def elimina_fornitore(id):
    fornitore = Fornitore.query.get_or_404(id)
    nome = fornitore.nome
    db.session.delete(fornitore)
    db.session.commit()

    flash(f"🗑️ Fornitore '{nome}' eliminato!", "info")
    return redirect(url_for("fornitori"))


@app.route("/report", methods=["GET", "POST"])
@login_required
def report():
    rep_incasso = 0.0
    rep_vendite = 0
    rep_guadagno = 0.0
    rep_margine = 0.0

    incasso_negozio = 0.0
    pezzi_negozio = 0
    incasso_ecommerce = 0.0
    pezzi_ecommerce = 0

    dettagli_filtrati = []

    data_inizio = request.form.get("data_inizio") or request.args.get("data_inizio")
    data_fine = request.form.get("data_fine") or request.args.get("data_fine")
    canale_selezionato = (
        request.form.get("canale") or request.args.get("canale") or "Tutti"
    )

    query = Vendita.query

    if data_inizio:
        d_inizio = datetime.strptime(data_inizio, "%Y-%m-%d")
        query = query.filter(Vendita.data_vendita >= d_inizio)
    if data_fine:
        d_fine = datetime.strptime(data_fine + " 23:59:59", "%Y-%m-%d %H:%M:%S")
        query = query.filter(Vendita.data_vendita <= d_fine)

    vendite_periodo = query.order_by(Vendita.data_vendita.desc()).all()

    for v in vendite_periodo:
        canale_v = (v.canale or "Negozio").strip()
        pezzi_v = (
            sum(d.quantita for d in v.dettagli) if getattr(v, "dettagli", None) else 0
        )

        if canale_v == "Ecommerce":
            incasso_ecommerce += v.importo_totale_incassato or 0.0
            pezzi_ecommerce += pezzi_v
        else:
            incasso_negozio += v.importo_totale_incassato or 0.0
            pezzi_negozio += pezzi_v

        if canale_selezionato != "Tutti" and canale_v != canale_selezionato:
            continue

        rep_incasso += v.importo_totale_incassato or 0.0
        rep_guadagno += v.importo_totale_guadagnato or 0.0
        if getattr(v, "dettagli", None):
            for d in v.dettagli:
                rep_vendite += d.quantita
                dettagli_filtrati.append(d)

    if rep_incasso > 0:
        rep_margine = (rep_guadagno / rep_incasso) * 100.0

    return render_template(
        "report.html",
        rep_incasso=rep_incasso,
        rep_pezzi=rep_vendite,
        rep_guadagno=rep_guadagno,
        rep_margine=rep_margine,
        incasso_negozio=incasso_negozio,
        pezzi_negozio=pezzi_negozio,
        incasso_ecommerce=incasso_ecommerce,
        pezzi_ecommerce=pezzi_ecommerce,
        canale_selezionato=canale_selezionato,
        dettagli=dettagli_filtrati,
        data_inizio=data_inizio or "",
        data_fine=data_fine or "",
    )


# -------------------------------------------------------------------
# TOOLS E RETTIFICA MAGAZZINO
# -------------------------------------------------------------------


@app.route("/tools")
@login_required
def tools():
    varianti = VarianteArticolo.query.all()
    fornitori_list = Fornitore.query.order_by(Fornitore.nome.asc()).all()
    ultime_vendite = Vendita.query.order_by(Vendita.data_vendita.desc()).limit(10).all()

    return render_template(
        "tools.html",
        varianti=varianti,
        fornitori=fornitori_list,
        ultime_vendite=ultime_vendite,
    )


@app.route("/storna-vendita/<int:vendita_id>", methods=["POST"])
@login_required
def storna_vendita(vendita_id):
    vendita = Vendita.query.get_or_404(vendita_id)

    try:
        for dett in vendita.dettagli:
            variante = dett.variante
            if variante:
                variante.giacenza += dett.quantita
                sincronizza_stratoos_async(
                    barcode=variante.barcode,
                    codice_modello=variante.articolo.codice_modello,
                    nuova_giacenza=variante.giacenza,
                )
            db.session.delete(dett)

        db.session.delete(vendita)
        db.session.commit()
        flash(
            f"✅ Vendita #{vendita_id} annullata con successo! Giacenza ripristinata e cassa allineata.",
            "success",
        )
    except Exception as e:
        db.session.rollback()
        flash(f"❌ Errore durante l'annullamento della vendita: {e}", "danger")

    return redirect(url_for("tools"))


@app.route("/tools/regola/<int:variante_id>/<azione>", methods=["POST"])
@login_required
def regola_giacenza(variante_id, azione):
    variante = VarianteArticolo.query.get_or_404(variante_id)

    if azione == "piu":
        variante.giacenza += 1
        flash(f"➕ Giacenza aumentata per {variante.articolo.nome}", "success")
    elif azione == "meno":
        if variante.giacenza > 0:
            variante.giacenza -= 1
            flash(f"➖ Giacenza ridotta per {variante.articolo.nome}", "warning")
        else:
            flash("⚠️ Impossibile ridurre la giacenza sotto zero!", "danger")
    elif azione == "elimina":
        db.session.delete(variante)
        db.session.commit()
        flash("🗑️ Articolo eliminato dal magazzino!", "info")
        return redirect(url_for("tools"))

    db.session.commit()

    sincronizza_stratoos_async(
        barcode=variante.barcode,
        codice_modello=variante.articolo.codice_modello,
        nuova_giacenza=variante.giacenza,
    )

    return redirect(url_for("tools"))


@app.route("/tools/modifica/<int:variante_id>", methods=["POST"])
@login_required
def modifica_variante(variante_id):
    variante = VarianteArticolo.query.get_or_404(variante_id)
    articolo = variante.articolo

    articolo.nome = request.form.get("nome", "").strip()
    fid = request.form.get("fornitore_id")
    articolo.fornitore_id = int(fid) if fid else None
    articolo.tipologia = request.form.get("tipologia", "").strip()
    articolo.prezzo_acquisto = float(request.form.get("prezzo_acquisto") or 0)
    articolo.prezzo_listino = float(request.form.get("prezzo_listino") or 0)

    variante.colore = request.form.get("colore", "").strip()
    variante.taglia_numero = request.form.get("taglia_numero", "").strip()
    variante.barcode = request.form.get("barcode", "").strip()
    variante.giacenza = int(request.form.get("giacenza") or 0)

    db.session.commit()

    sincronizza_stratoos_async(
        barcode=variante.barcode,
        codice_modello=articolo.codice_modello,
        nuova_giacenza=variante.giacenza,
    )

    sincronizza_prezzo_async(
        codice_modello=articolo.codice_modello,
        nuovo_prezzo=articolo.prezzo_listino,
    )

    flash("✏️ Dettagli articolo modificati con successo!", "success")
    return redirect(url_for("tools"))


@app.route("/tools/aggiungi-variante/<int:variante_id>", methods=["POST"])
@login_required
def aggiungi_variante_da_tools(variante_id):
    variante_rif = VarianteArticolo.query.get_or_404(variante_id)
    articolo = variante_rif.articolo

    colore = request.form.get("colore", "").strip() or variante_rif.colore or "Nero"
    taglia_numero = request.form.get("taglia_numero", "").strip() or "TU"
    barcode = request.form.get("barcode", "").strip()
    qta = int(request.form.get("quantita") or 1)

    if qta < 1:
        flash("⚠️ La quantità da aggiungere deve essere almeno 1 paio.", "danger")
        return redirect(url_for("tools"))

    # 1. Controllo se il barcode esiste già nel database
    if barcode:
        var_by_bc = VarianteArticolo.query.filter_by(barcode=barcode).first()
        if var_by_bc:
            if var_by_bc.articolo_id == articolo.id:
                var_by_bc.giacenza += qta
                db.session.commit()
                sincronizza_stratoos_async(
                    barcode=var_by_bc.barcode,
                    codice_modello=articolo.codice_modello,
                    nuova_giacenza=var_by_bc.giacenza,
                )
                flash(
                    f"➕ Riassortimento registrato: +{qta} pz su {articolo.nome} (Tg. {var_by_bc.taglia_numero})! Nuova giacenza: {var_by_bc.giacenza} pz.",
                    "success",
                )
                return redirect(url_for("tools"))
            else:
                flash(
                    f"⚠️ Attenzione: il barcode {barcode} appartiene già a un altro articolo ({var_by_bc.articolo.codice_modello} - {var_by_bc.articolo.nome})!",
                    "danger",
                )
                return redirect(url_for("tools"))

    # 2. Controllo se esiste già la stessa combinazione Colore + Taglia su questo modello
    var_stessa_taglia = VarianteArticolo.query.filter(
        VarianteArticolo.articolo_id == articolo.id,
        func.lower(VarianteArticolo.colore) == colore.lower(),
        func.lower(VarianteArticolo.taglia_numero) == taglia_numero.lower(),
    ).first()

    if var_stessa_taglia:
        var_stessa_taglia.giacenza += qta
        if barcode and not var_stessa_taglia.barcode:
            var_stessa_taglia.barcode = barcode
        db.session.commit()
        sincronizza_stratoos_async(
            barcode=var_stessa_taglia.barcode,
            codice_modello=articolo.codice_modello,
            nuova_giacenza=var_stessa_taglia.giacenza,
        )
        flash(
            f"➕ Taglia {var_stessa_taglia.taglia_numero} ({var_stessa_taglia.colore}) già presente: aggiunti +{qta} pz! Nuova giacenza: {var_stessa_taglia.giacenza} pz.",
            "success",
        )
        return redirect(url_for("tools"))

    # 3. Altrimenti crea la nuova taglia collegata allo stesso codice modello
    if not barcode:
        barcode = f"VR{datetime.now().strftime('%y%m%d%H%M%S')}{random.randint(10, 99)}"

    nuova_var = VarianteArticolo(
        articolo_id=articolo.id,
        barcode=barcode,
        colore=colore,
        taglia_numero=taglia_numero,
        giacenza=qta,
    )
    db.session.add(nuova_var)
    db.session.commit()

    sincronizza_stratoos_async(
        barcode=nuova_var.barcode,
        codice_modello=articolo.codice_modello,
        nuova_giacenza=nuova_var.giacenza,
    )

    flash(
        f"✅ Aggiunta nuova taglia {taglia_numero} ({colore}) a {articolo.codice_modello} ({qta} pz) e sincronizzata su Stratoos!",
        "success",
    )
    return redirect(url_for("tools"))


# -------------------------------------------------------------------
# SCADENZIARIO (Con storico e rate libere manuali)
# -------------------------------------------------------------------


def calcola_fine_mese(dt_base, mesi_in_avanti):
    """Calcola l'ultimo giorno del mese dopo N mesi."""
    anno = dt_base.year + (dt_base.month + mesi_in_avanti - 1) // 12
    mese = (dt_base.month + mesi_in_avanti - 1) % 12 + 1
    ultimo_giorno = calendar.monthrange(anno, mese)[1]
    return date(anno, mese, ultimo_giorno)


@app.route("/scadenziario", methods=["GET", "POST"])
@login_required
def scadenziario():
    if request.method == "POST":
        fornitore_id = request.form.get("fornitore_id")
        descrizione_base = (
            request.form.get("descrizione", "").strip() or "Fattura Fornitore"
        )
        importo_totale = float(request.form.get("importo") or 0.0)
        dilazione = request.form.get("dilazione", "singola")
        data_rif_str = request.form.get("data_riferimento")

        if not data_rif_str:
            data_rif = date.today()
        else:
            data_rif = datetime.strptime(data_rif_str, "%Y-%m-%d").date()

        # CASO 1: PIANO LIBERO / RATE PERSONALIZZATE
        if dilazione == "libero":
            date_rate = request.form.getlist("rate_data[]")
            importi_rate = request.form.getlist("rate_importo[]")

            rate_valide = []
            for d_str, imp_str in zip(date_rate, importi_rate):
                d_str = d_str.strip()
                imp = float(imp_str or 0.0)
                if d_str and imp > 0:
                    rate_valide.append(
                        (datetime.strptime(d_str, "%Y-%m-%d").date(), round(imp, 2))
                    )

            if not rate_valide:
                flash(
                    "⚠️ Devi inserire almeno una rata con data e importo validi!",
                    "danger",
                )
                return redirect(url_for("scadenziario"))

            n_rate = len(rate_valide)
            for i, (dt_scad, imp_effettivo) in enumerate(rate_valide):
                desc_rata = (
                    f"{descrizione_base} (Rata {i+1}/{n_rate})"
                    if n_rate > 1
                    else descrizione_base
                )
                scad = Scadenza(
                    fornitore_id=fornitore_id,
                    descrizione=desc_rata,
                    importo=imp_effettivo,
                    data_scadenza=dt_scad,
                    pagato=False,
                )
                db.session.add(scad)

            db.session.commit()
            flash(f"✅ Create con successo {n_rate} rate personalizzate!", "success")
            return redirect(url_for("scadenziario"))

        # CASO 2: PIANI PREDEFINITI
        piani = {
            "singola": [0],
            "30": [30],
            "30_60": [30, 60],
            "30_60_90": [30, 60, 90],
            "30_60_90_120": [30, 60, 90, 120],
            "30_fm": ("fm", [1]),
            "30_60_fm": ("fm", [1, 2]),
            "30_60_90_fm": ("fm", [1, 2, 3]),
            "60_90_120_fm": ("fm", [2, 3, 4]),
        }

        piano_scelto = piani.get(dilazione, [0])

        if dilazione == "singola":
            data_scadenza_str = request.form.get("data_scadenza")
            data_scad = (
                datetime.strptime(data_scadenza_str, "%Y-%m-%d").date()
                if data_scadenza_str
                else data_rif
            )
            scad = Scadenza(
                fornitore_id=fornitore_id,
                descrizione=descrizione_base,
                importo=importo_totale,
                data_scadenza=data_scad,
                pagato=False,
            )
            db.session.add(scad)
        else:
            is_fm = isinstance(piano_scelto, tuple) and piano_scelto[0] == "fm"
            offsets = piano_scelto[1] if is_fm else piano_scelto
            n_rate = len(offsets)

            importo_rata = round(importo_totale / n_rate, 2)
            somma_assegnata = 0.0

            for i, offset in enumerate(offsets):
                num_rata = i + 1
                if num_rata == n_rate:
                    importo_effettivo = round(importo_totale - somma_assegnata, 2)
                else:
                    importo_effettivo = importo_rata
                    somma_assegnata += importo_rata

                if is_fm:
                    dt_scadenza = calcola_fine_mese(data_rif, offset)
                else:
                    dt_scadenza = data_rif + timedelta(days=offset)

                desc_rata = f"{descrizione_base} (Rata {num_rata}/{n_rate})"
                scad = Scadenza(
                    fornitore_id=fornitore_id,
                    descrizione=desc_rata,
                    importo=importo_effettivo,
                    data_scadenza=dt_scadenza,
                    pagato=False,
                )
                db.session.add(scad)

        db.session.commit()
        flash("✅ Scadenza/e create con successo!", "success")
        return redirect(url_for("scadenziario"))

    lista_fornitori = Fornitore.query.order_by(Fornitore.nome.asc()).all()

    lista_scadenze = (
        Scadenza.query.filter_by(pagato=False)
        .order_by(Scadenza.data_scadenza.asc())
        .all()
    )

    scadenze_saldate = (
        Scadenza.query.filter_by(pagato=True)
        .order_by(Scadenza.data_scadenza.desc())
        .limit(50)
        .all()
    )

    oggi = date.today()
    return render_template(
        "scadenziario.html",
        fornitori=lista_fornitori,
        scadenze=lista_scadenze,
        scadenze_saldate=scadenze_saldate,
        oggi=oggi,
    )


@app.route("/scadenziario/paga/<int:id>", methods=["POST"])
@login_required
def paga_scadenza(id):
    scadenza = Scadenza.query.get_or_404(id)
    scadenza.pagato = True
    db.session.commit()
    flash(
        f"✅ Fattura/Rata di {scadenza.fornitore.nome} segnata come pagata!", "success"
    )
    return redirect(url_for("scadenziario"))


@app.route("/scadenziario/riapri/<int:id>", methods=["POST"])
@login_required
def riapri_scadenza(id):
    scadenza = Scadenza.query.get_or_404(id)
    scadenza.pagato = False
    db.session.commit()
    flash(
        f"🔄 Pagamento di {scadenza.fornitore.nome} ripristinato nello scadenziario attivo!",
        "info",
    )
    return redirect(url_for("scadenziario"))


if __name__ == "__main__":
    app.run(debug=True, port=5000)
