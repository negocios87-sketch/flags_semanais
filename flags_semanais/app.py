import os
import io
import csv
import pytz
import traceback
import unicodedata
import requests
from datetime import date, timedelta, datetime
from calendar import monthrange
from flask import Flask, render_template, jsonify

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-key-change-me")

# ─── Pipedrive ────────────────────────────────────────────────────────────────
PIPE_API_KEY  = os.environ.get("PIPE_API_KEY", "")
BASE_V1       = "https://boardacademy.pipedrive.com/api/v1"

FILTER_DEALS      = 74674
FILTER_ACTIVITIES = 1310451
FILTER_DEALS_RV   = 1431880

CF_MULT = "7e0e43c2734751f77be292a72527f638a850ad50"
CF_QUAL = "a6f13cc27c8d041f3af4091283ce0d4fe0913875"

# ─── Google Sheets ────────────────────────────────────────────────────────────
_SHEET_ID = (
    "2PACX-1vSvwO3Ag2f2cbkVgR1pJZp6fANQcbualGKlAG50fmOljuEGKZ1gJBbSAjRdO3SomXUEVQOWnTvlfHRd"
)
SHEET_BASE = (
    f"https://docs.google.com/spreadsheets/d/e/{_SHEET_ID}"
    "/pub?single=true&output=csv&gid={gid}"
)
GID_COLABORADORES = 1782440078
GID_METAS         = 0
GID_FERIADOS      = 1010928978

FOTO_BASE = "https://raw.githubusercontent.com/negocios87-sketch/fotos_time_comercial/main/{}.jpg"
TZ_BR     = pytz.timezone("America/Sao_Paulo")


# ─── Utilitários ──────────────────────────────────────────────────────────────
def norm(s):
    return unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().strip().lower()


def safe_div(a, b):
    return float(a) / float(b) if b else 0.0


def parse_float(s):
    """
    Suporta:
      BR com decimal:  "1.234,56" → 1234.56
      BR só milhar:    "5.000"    → 5000.0
      Internacional:   "1200.50"  → 1200.5
      Puro:            "50000"    → 50000.0
    """
    import re as _re
    if s is None:
        return 0.0
    s = str(s).replace("R$", "").replace(" ", "").strip()
    if not s:
        return 0.0
    if "," in s:
        # Formato BR com decimal — "." é separador de milhar
        s = s.replace(".", "").replace(",", ".")
    elif _re.search(r"\.\d{3}($|\D)", s) and s.count(".") == 1:
        # "5.000" — "." seguido de exatamente 3 dígitos → separador de milhar
        s = s.replace(".", "")
    # Caso contrário: ponto decimal padrão ("1200.50") ou inteiro
    try:
        return float(s)
    except Exception:
        return 0.0


def get_owner_id(user_field):
    """Lida com user_id que pode ser dict {id:X} ou inteiro."""
    if isinstance(user_field, dict):
        return user_field.get("id")
    try:
        return int(user_field)
    except Exception:
        return None


def extract_cf_id(raw):
    """Custom fields de usuário podem vir como dict {id:X} ou int."""
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw.get("id")
    try:
        return int(raw)
    except Exception:
        return None


# ─── Google Sheets ────────────────────────────────────────────────────────────
def fetch_csv(gid):
    url = SHEET_BASE.format(gid=gid)
    r = requests.get(url, timeout=30)
    r.encoding = "utf-8-sig"
    return list(csv.DictReader(io.StringIO(r.text)))


def buscar_feriados():
    rows = fetch_csv(GID_FERIADOS)
    feriados = set()
    for row in rows:
        for v in row.values():
            v = str(v).strip()
            if not v:
                continue
            for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d/%m/%y"):
                try:
                    feriados.add(datetime.strptime(v, fmt).date())
                    break
                except Exception:
                    pass
    return feriados


def buscar_colaboradores():
    return fetch_csv(GID_COLABORADORES)


def buscar_metas_todas():
    return fetch_csv(GID_METAS)


# ─── Pipedrive ────────────────────────────────────────────────────────────────
def pipe_get_all(endpoint, filter_id):
    items, start, limit = [], 0, 500
    while True:
        r = requests.get(
            f"{BASE_V1}{endpoint}",
            params={
                "api_token": PIPE_API_KEY,
                "filter_id": filter_id,
                "limit": limit,
                "start": start,
            },
            timeout=90,
        )
        data = r.json()
        batch = data.get("data") or []
        items.extend(batch)
        pag = (data.get("additional_data") or {}).get("pagination") or {}
        if not pag.get("more_items_in_collection"):
            break
        start += limit
    return items


def buscar_pipe_users():
    items, start = [], 0
    while True:
        r = requests.get(
            f"{BASE_V1}/users",
            params={"api_token": PIPE_API_KEY, "limit": 500, "start": start},
            timeout=30,
        )
        data = r.json()
        batch = data.get("data") or []
        items.extend(batch)
        pag = (data.get("additional_data") or {}).get("pagination") or {}
        if not pag.get("more_items_in_collection"):
            break
        start += 500
    return items


def won_time_br(deal):
    wt = deal.get("won_time", "")
    if not wt:
        return None
    try:
        dt_utc = datetime.strptime(wt, "%Y-%m-%d %H:%M:%S").replace(tzinfo=pytz.utc)
        return dt_utc.astimezone(TZ_BR).date()
    except Exception:
        return None


# ─── Semanas ──────────────────────────────────────────────────────────────────
def get_semanas():
    """Últimas 4 semanas completas (seg→dom) antes da semana atual."""
    today = date.today()
    inicio_atual = today - timedelta(days=today.weekday())
    semanas = []
    for i in range(4, 0, -1):
        seg = inicio_atual - timedelta(weeks=i)
        dom = seg + timedelta(days=6)
        semanas.append((seg, dom))
    return semanas


# ─── Dias úteis ───────────────────────────────────────────────────────────────
def du_mes_real(ano, mes, feriados):
    count = 0
    d = date(ano, mes, 1)
    _, last = monthrange(ano, mes)
    fim = date(ano, mes, last)
    while d <= fim:
        if d.weekday() < 5 and d not in feriados:
            count += 1
        d += timedelta(days=1)
    return count


# ─── Meta semanal proporcional ────────────────────────────────────────────────
def meta_semanal(nome_norm, seg, dom, metas_dict, feriados):
    """
    Retorna (meta_fin, meta_reu) proporcional à semana.
    Se a semana pegar 2 meses, calcula separado e soma.
    """
    dias_por_mes: dict[tuple, int] = {}
    d = seg
    while d <= dom:
        if d.weekday() < 5 and d not in feriados:
            k = (d.year, d.month)
            dias_por_mes[k] = dias_por_mes.get(k, 0) + 1
        d += timedelta(days=1)

    meta_fin, meta_reu = 0.0, 0.0
    for (ano, mes), du_sem in dias_por_mes.items():
        key = (ano, mes, nome_norm)
        if key not in metas_dict:
            continue
        m = metas_dict[key]
        du = m["du_mes"]
        if du == 0:
            continue
        meta_fin += m["meta_fin"] / du * du_sem
        meta_reu += m["meta_reu"] / du * du_sem

    return meta_fin, meta_reu


# ─── Flags ────────────────────────────────────────────────────────────────────
def flag_info(pct):
    if pct >= 1.20:
        return "🔵", "#0b2340", "#4a9eff"
    if pct >= 1.00:
        return "🟢", "#0b2b0b", "#3ddc84"
    if pct >= 0.701:
        return "🟡", "#2b2b00", "#ffd700"
    if pct >= 0.20:
        return "🔴", "#2b0b0b", "#ff5555"
    return "⚫", "#111111", "#777777"


# ─── Routes ───────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/flags")
def api_flags():
    try:
        # ── Sheets ──────────────────────────────────────────────────────────
        feriados      = buscar_feriados()
        colaboradores = buscar_colaboradores()
        metas_rows    = buscar_metas_todas()

        # ── Parse metas ─────────────────────────────────────────────────────
        MESES_PT = [
            "janeiro", "fevereiro", "marco", "abril", "maio", "junho",
            "julho", "agosto", "setembro", "outubro", "novembro", "dezembro",
        ]
        metas_dict: dict = {}

        for row in metas_rows:
            # normaliza chaves para busca case/accent-insensitive
            rn = {norm(k): v for k, v in row.items()}
            try:
                ano = int(str(rn.get("ano", "")).strip())

                mes_raw = str(
                    rn.get("mes") or rn.get("m\u00eas") or ""
                ).strip()
                try:
                    mes = int(mes_raw)
                except Exception:
                    mn = norm(mes_raw.replace("ç", "c").replace("ã", "a"))
                    mes = next(
                        (i + 1 for i, m in enumerate(MESES_PT) if mn == m or mn in m),
                        None,
                    )
                    if not mes:
                        continue

                nome = str(row.get("Nome") or row.get("nome") or "").strip()
                if not nome:
                    continue

                meta_reu = parse_float(
                    rn.get("meta de reunioes")
                    or rn.get("meta de reuni\u00f5es")
                    or rn.get("meta reunioes")
                    or 0
                )
                meta_fin = parse_float(
                    rn.get("meta financeira") or 0
                )
                du = parse_float(
                    rn.get("dias uteis") or rn.get("dias \u00fateis") or 0
                )
                if du == 0:
                    du = du_mes_real(ano, mes, feriados)

                metas_dict[(ano, mes, norm(nome))] = {
                    "meta_fin": meta_fin,
                    "meta_reu": meta_reu,
                    "du_mes": du,
                }
            except Exception:
                continue

        # ── Pipedrive users ─────────────────────────────────────────────────
        pipe_users = buscar_pipe_users()

        def match_user(nome: str):
            nn = norm(nome)
            for u in pipe_users:
                if norm(u.get("name", "")) == nn:
                    return u["id"]
            # fallback: primeiro nome
            first = nn.split()[0] if nn.split() else ""
            for u in pipe_users:
                if first and norm(u.get("name", "")).split()[0:1] == [first]:
                    return u["id"]
            return None

        # ── Pipedrive data ──────────────────────────────────────────────────
        deals_raw = pipe_get_all("/deals", FILTER_DEALS)
        acts_raw  = pipe_get_all("/activities", FILTER_ACTIVITIES)
        rv_raw    = pipe_get_all("/deals", FILTER_DEALS_RV)

        # ── Processar deals ganhos ───────────────────────────────────────────
        deals_ganhos = []
        for d in deals_raw:
            wt = won_time_br(d)
            if not wt:
                continue
            mult = parse_float(d.get(CF_MULT) or 1) or 1.0
            qual = extract_cf_id(d.get(CF_QUAL))
            owner = get_owner_id(d.get("user_id"))
            deals_ganhos.append({
                "won_date":   wt,
                "owner_id":   owner,
                "valor_mult": parse_float(d.get("value", 0)) * mult,
                "qual_id":    qual,
                "id":         d.get("id"),
            })

        # ── RV: conjunto de deal_ids e seus owners ───────────────────────────
        rv_ids    = {d.get("id") for d in rv_raw}
        rv_owners = {
            d.get("id"): get_owner_id(d.get("user_id"))
            for d in rv_raw
        }

        # ── Processar atividades concluídas ──────────────────────────────────
        acts_done = []
        for a in acts_raw:
            if not a.get("done"):
                continue
            dd = str(a.get("due_date") or "")
            if not dd:
                continue
            try:
                due = datetime.strptime(dd[:10], "%Y-%m-%d").date()
            except Exception:
                continue
            acts_done.append({
                "due_date": due,
                "owner_id": a.get("user_id") or a.get("assigned_to_user_id"),
                "deal_id":  a.get("deal_id"),
            })

        # ── Separar colaboradores ativos ─────────────────────────────────────
        closers, sdrs = [], []
        for col in colaboradores:
            status = norm(
                col.get("Status") or col.get("status") or ""
            )
            if status not in ("ativo", "ativa", "active", "sim", "yes", "1"):
                continue
            cargo_raw = str(
                col.get("Cargo") or col.get("cargo") or ""
            ).strip()
            cargo_n = norm(cargo_raw)
            nome = str(col.get("Nome") or col.get("nome") or "").strip()
            time_ = str(
                col.get("Subárea") or col.get("Sub-área") or
                col.get("subarea") or col.get("Time") or col.get("time") or ""
            ).strip()
            if not nome:
                continue
            p = {"nome": nome, "time": time_, "cargo": cargo_raw}
            if "closer" in cargo_n:
                closers.append(p)
            elif "sdr" in cargo_n:
                sdrs.append(p)

        # ── Semanas ───────────────────────────────────────────────────────────
        semanas = get_semanas()

        # ── Calculadores por tipo ─────────────────────────────────────────────
        def calc_closer(pipe_id, seg, dom, meta_fin, meta_reu):
            if not meta_fin:
                return None
            realizado = sum(
                d["valor_mult"]
                for d in deals_ganhos
                if d["owner_id"] == pipe_id and seg <= d["won_date"] <= dom
            )
            pct = safe_div(realizado, meta_fin)
            emoji, bg, clr = flag_info(pct)
            return {
                "tipo": "closer",
                "emoji": emoji, "bg": bg, "clr": clr,
                "pct": round(pct * 100, 1),
                "meta_fin": round(meta_fin, 2),
                "realizado_fin": round(realizado, 2),
            }

        def calc_sdr(pipe_id, seg, dom, meta_fin, meta_reu):
            if not meta_fin and not meta_reu:
                return None

            reunioes = sum(
                1
                for a in acts_done
                if a["owner_id"] == pipe_id
                and seg <= a["due_date"] <= dom
                and a.get("deal_id") in rv_ids
                and rv_owners.get(a.get("deal_id")) != pipe_id
            )

            realizado_fin = sum(
                d["valor_mult"]
                for d in deals_ganhos
                if d["qual_id"] == pipe_id and seg <= d["won_date"] <= dom
            )

            pct_reu = safe_div(reunioes, meta_reu) if meta_reu else 0.0
            pct_fin = safe_div(realizado_fin, meta_fin) if meta_fin else 0.0

            if meta_reu and meta_fin:
                pct = 0.7 * pct_reu + 0.3 * pct_fin
            elif meta_reu:
                pct = pct_reu
            else:
                pct = pct_fin

            emoji, bg, clr = flag_info(pct)
            return {
                "tipo": "sdr",
                "emoji": emoji, "bg": bg, "clr": clr,
                "pct": round(pct * 100, 1),
                "meta_fin": round(meta_fin, 2),
                "meta_reu": round(meta_reu, 2),
                "realizado_fin": round(realizado_fin, 2),
                "realizado_reu": reunioes,
                "pct_reu": round(pct_reu * 100, 1),
                "pct_fin": round(pct_fin * 100, 1),
            }

        # ── Montar tabelas ────────────────────────────────────────────────────
        def build_table(pessoas, calc_fn):
            result = []
            for p in pessoas:
                pid = match_user(p["nome"])
                weeks = []
                for seg, dom in semanas:
                    mf, mr = meta_semanal(
                        norm(p["nome"]), seg, dom, metas_dict, feriados
                    )
                    cell = calc_fn(pid, seg, dom, mf, mr)
                    weeks.append({
                        "label": f"{seg.strftime('%d/%m')} – {dom.strftime('%d/%m')}",
                        "cell": cell,
                    })
                first_name = p["nome"].split()[0]
                result.append({
                    "nome": p["nome"],
                    "time": p["time"],
                    "cargo": p["cargo"],
                    "foto": FOTO_BASE.format(first_name),
                    "semanas": weeks,
                })
            return result

        sem_labels = [
            f"{s.strftime('%d/%m')} – {e.strftime('%d/%m')}"
            for s, e in semanas
        ]

        return jsonify({
            "ok":       True,
            "semanas":  sem_labels,
            "closers":  build_table(closers, calc_closer),
            "sdrs":     build_table(sdrs, calc_sdr),
            "updated":  datetime.now(TZ_BR).strftime("%d/%m/%Y %H:%M"),
        })

    except Exception as e:
        return jsonify({
            "ok":    False,
            "error": str(e),
            "trace": traceback.format_exc(),
        })


if __name__ == "__main__":
    app.run(debug=True, port=5000)
