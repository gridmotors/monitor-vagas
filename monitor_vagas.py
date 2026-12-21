#!/usr/bin/env python3
"""
Monitor de vagas Gupy
---------------------
Busca vagas novas no portal público da Gupy, compara cada uma com o seu
currículo, dá uma nota de 0 a 100 e avisa por e-mail, WhatsApp e/ou
notificação do sistema operacional quando a nota passa do mínimo.

Uso:
  python monitor_vagas.py                     # fica rodando (intervalo do config)
  python monitor_vagas.py --uma-vez           # roda um ciclo e sai (GitHub Actions / cron)
  python monitor_vagas.py --testar-notificacao
  python monitor_vagas.py --simular vagas.json   # usa um arquivo local no lugar da Gupy
"""

import argparse
import html
import json
import os
import re
import smtplib
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from pathlib import Path

PASTA = Path(__file__).resolve().parent
API_GUPY = "https://portal.gupy.io/api/job-search/jobs"  # endpoint atual (o antigo foi desligado em out/2026)
ARQ_VISTAS = PASTA / "vagas_vistas.json"

STOPWORDS = set("""
a o as os e de da do das dos em no na nos nas um uma uns umas para por pelo pela
com sem sob sobre entre ate que se ou ao aos como mais menos muito muita seu sua
seus suas nosso nossa voce voces ele ela eles elas isso esta este estes estas
ser estar ter ja nao sim tambem bem cada todo toda todos todas outro outra onde
quando qual quais pois porque area areas empresa empresas vaga vagas trabalho
atividades atividade experiencia conhecimento conhecimentos requisitos desejavel
desejaveis responsabilidades beneficios local horario anos ano dia dias time
equipe forma parte buscamos procuramos junte venha oportunidade candidato pessoa
pessoas profissional nivel sera serao sao foi deve devem bom boa grande novo nova
the and for with you our your are job
""".split())


# ----------------------------------------------------------------- utilidades
def normalizar(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto or "")
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return texto.lower()


def limpar_html(texto: str) -> str:
    texto = re.sub(r"<[^>]+>", " ", texto or "")
    return html.unescape(texto)


def palavras(texto: str) -> list[str]:
    return [
        p for p in re.findall(r"[a-z0-9][a-z0-9+#]*", normalizar(texto))
        if p not in STOPWORDS and (len(p) >= 3 or p in {"bi", "ti", "rh", "ux", "ui", "r", "c#", "go"})
    ]


# No GitHub Actions os logs de um repositório público são visíveis: ali só registramos contagens.
DISCRETO = bool(os.environ.get("GITHUB_ACTIONS"))


def log(msg: str) -> None:
    print(f"[{datetime.now():%d/%m %H:%M:%S}] {msg}", flush=True)


# ------------------------------------------------------------- configuração
def carregar_config(caminho: Path) -> dict:
    # Na nuvem a configuração vem do segredo CONFIG_JSON (não fica pública no repositório).
    if os.environ.get("CONFIG_JSON", "").strip():
        cfg = json.loads(os.environ["CONFIG_JSON"])
    else:
        if not caminho.exists():
            sys.exit(f"Configuração não encontrada: {caminho} (copie config.exemplo.json)")
        with open(caminho, encoding="utf-8") as f:
            cfg = json.load(f)
    # Segredos podem (e devem) vir de variáveis de ambiente.
    env = {
        ("email", "usuario"): "EMAIL_USUARIO",
        ("email", "senha"): "EMAIL_SENHA",
        ("email", "destino"): "EMAIL_DESTINO",
        ("whatsapp", "numero"): "WHATSAPP_NUMERO",
        ("whatsapp", "apikey"): "CALLMEBOT_APIKEY",
        ("celular", "topico"): "NTFY_TOPICO",
    }
    for (secao, chave), var in env.items():
        if os.environ.get(var):
            cfg.setdefault("notificacoes", {}).setdefault(secao, {})[chave] = os.environ[var]
    return cfg


# ---------------------------------------------------------------- currículo
def ler_curriculo(caminho: Path) -> str:
    if not caminho.exists():
        sys.exit(f"Currículo não encontrado: {caminho}")
    ext = caminho.suffix.lower()
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            sys.exit("Para ler PDF, instale: pip install pypdf  (ou salve o currículo como .txt)")
        return "\n".join((p.extract_text() or "") for p in PdfReader(str(caminho)).pages)
    if ext == ".docx":
        with zipfile.ZipFile(caminho) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
        xml = re.sub(r"</w:p>", "\n", xml)
        return html.unescape(re.sub(r"<[^>]+>", "", xml))
    return caminho.read_text(encoding="utf-8", errors="ignore")


def perfil_do_curriculo(texto_cv: str, limite: int = 60) -> set[str]:
    """Palavras mais frequentes do currículo (o 'vocabulário' do seu perfil)."""
    contagem = Counter(palavras(texto_cv))
    return {p for p, _ in contagem.most_common(limite)} | set(contagem)


# -------------------------------------------------------------------- Gupy
def buscar_gupy(termo: str, limite: int = 100) -> list[dict]:
    params = urllib.parse.urlencode({"jobName": termo, "limit": limite, "offset": 0})
    req = urllib.request.Request(
        f"{API_GUPY}?{params}",
        headers={"User-Agent": "Mozilla/5.0 (monitor de vagas pessoal)", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        dados = json.load(r)
    return dados.get("data", []) if isinstance(dados, dict) else dados


API_SOLIDES = "https://vagas.solides.com.br/api/vacancies"


def buscar_solides(termo: str, limite: int = 20) -> list[dict]:
    """Portal público Sólides Vagas (no máximo 20 por página). Converte para o formato da Gupy."""
    params = urllib.parse.urlencode({"title": termo, "take": limite, "page": 1}, quote_via=urllib.parse.quote)
    req = urllib.request.Request(
        f"{API_SOLIDES}?{params}",
        headers={"User-Agent": "Mozilla/5.0 (monitor de vagas pessoal)", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        dados = json.load(r)
    hoje = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    vagas = []
    for v in dados.get("data", []):
        if v.get("isDisabled") or v.get("currentState") not in (None, "em_andamento"):
            continue
        if (v.get("date") or {}).get("due") and v["date"]["due"] < hoje:
            continue  # inscrições encerradas
        tipo = normalizar(v.get("jobType") or "")
        modelo = "remote" if v.get("homeOffice") or "remot" in tipo else "hybrid" if "hibrid" in tipo else "on-site"
        link = v.get("redirectLink") or ""
        if not link.startswith("http"):
            link = f"https://{v['slug']}.vagas.solides.com.br/vaga/{v['id']}" if v.get("slug") \
                else f"https://vagas.solides.com.br/vaga/{v['id']}"
        criada = v.get("createdAt")
        vagas.append({
            "id": f"s{v['id']}",
            "fonte": "Sólides",
            "name": (v.get("title") or "").strip(),
            "description": v.get("description") or "",
            "careerPageName": v.get("companyName") or "",
            "jobUrl": link,
            "city": (v.get("city") or {}).get("name", ""),
            "state": (v.get("state") or {}).get("name", ""),
            "workplaceType": modelo,
            "publishedDate": f"{criada}T12:00:00-03:00" if criada and len(criada) == 10 else criada,
        })
    return vagas


def publicada_em(vaga: dict) -> datetime | None:
    bruto = vaga.get("publishedDate") or vaga.get("published_date")
    if not bruto:
        return None
    try:
        return datetime.fromisoformat(bruto.replace("Z", "+00:00"))
    except ValueError:
        return None


def empresa_da_vaga(vaga: dict) -> str:
    """careerPageName às vezes é só um setor ("Hotéis"); o subdomínio do link diz a empresa."""
    m = re.match(r"https?://([^./]+)\.gupy\.io", vaga.get("jobUrl") or vaga.get("careerPageUrl") or "")
    nome, sub = vaga.get("careerPageName", ""), (m.group(1) if m else "")
    if sub and normalizar(sub).replace("-", "") not in normalizar(nome).replace(" ", ""):
        return f"{nome} · {sub}" if nome else sub
    return nome or sub


def eh_remota(vaga: dict) -> bool:
    return bool(vaga.get("isRemoteWork")) or normalizar(vaga.get("workplaceType", "")) == "remote"


def link_da_vaga(vaga: dict) -> str:
    if vaga.get("jobUrl"):
        return vaga["jobUrl"]
    pagina = vaga.get("careerPageUrl", "").rstrip("/")
    return f"{pagina}/jobs/{vaga.get('id')}" if pagina else f"https://portal.gupy.io/job/{vaga.get('id')}"


def passa_filtros(vaga: dict, f: dict) -> bool:
    titulo = normalizar(vaga.get("name", ""))
    if any(normalizar(p) in titulo for p in f.get("excluir_se_titulo_contiver", [])):
        return False

    empresas = [normalizar(e) for e in f.get("somente_empresas", [])]
    if empresas:
        nome_emp = normalizar(f"{vaga.get('careerPageName', '')} {vaga.get('careerPageUrl', '')} {vaga.get('jobUrl', '')}")
        if not any(e in nome_emp for e in empresas):
            return False

    if eh_remota(vaga):
        return f.get("aceitar_remoto", True)
    if normalizar(vaga.get("workplaceType", "")) == "hybrid" and not f.get("aceitar_hibrido", True):
        return False
    cidades = [normalizar(c) for c in f.get("cidades", [])]
    if cidades and normalizar(vaga.get("city", "")) not in cidades:
        return False
    estados = [normalizar(e) for e in f.get("estados", [])]
    if estados and normalizar(vaga.get("state", "")) not in estados:
        return False
    return True


# -------------------------------------------------------------------- nota
def avaliar(vaga: dict, cfg: dict, vocab_cv: set[str]) -> tuple[int, list[str]]:
    """Nota de 0 a 100 + motivos. Transparente de propósito: dá pra ajustar."""
    titulo = normalizar(vaga.get("name", ""))
    descricao = limpar_html(vaga.get("description", ""))
    texto_vaga = normalizar(f"{vaga.get('name', '')} {descricao}")
    motivos = []

    # 1) Cargo desejado no título (até 40)
    # Cada palavra do cargo precisa aparecer no título como início de palavra:
    # "consultor franquia" casa com "Consultor(a) de Franquias" e "Consultora de Franquia".
    tokens_titulo = re.findall(r"[a-z0-9]+", titulo)
    def casa(cargo: str) -> bool:
        ps = [w for w in re.findall(r"[a-z0-9]+", normalizar(cargo)) if w not in {"de", "da", "do", "das", "dos", "e", "em"}]
        return bool(ps) and all(any(t.startswith(w) for t in tokens_titulo) for w in ps)
    cargo_ok = next((normalizar(c) for c in cfg.get("cargos", []) if casa(c)), None)
    nota_cargo = 40 if cargo_ok else 0
    if cargo_ok:
        motivos.append(f"cargo: {cargo_ok}")

    # 2) Palavras-chave suas que aparecem na vaga (até 40)
    chaves = [normalizar(k) for k in cfg.get("palavras_chave", [])]
    achadas = [k for k in chaves if re.search(rf"(?<![a-z0-9]){re.escape(k)}", texto_vaga)]
    nota_chaves = round(40 * min(1, len(achadas) / max(1, min(len(chaves), 5)))) if chaves else 0
    if achadas:
        motivos.append("palavras-chave: " + ", ".join(achadas[:8]))

    # 3) Quanto do vocabulário da vaga está no seu currículo (até 20)
    termos_vaga = set(palavras(f"{vaga.get('name', '')} {descricao}"))
    if termos_vaga:
        comum = termos_vaga & vocab_cv
        nota_cv = round(20 * min(1, len(comum) / max(8, len(termos_vaga) * 0.35)))
    else:  # sem descrição na listagem: compara só o título
        comum = set(palavras(vaga.get("name", ""))) & vocab_cv
        nota_cv = 20 if comum else 0
    if comum:
        motivos.append("em comum com seu CV: " + ", ".join(sorted(comum)[:8]))

    return min(100, nota_cargo + nota_chaves + nota_cv), motivos


# ----------------------------------------------------------- notificações
def notificar_sistema(titulo: str, texto: str) -> None:
    try:
        from plyer import notification  # opcional: pip install plyer
        notification.notify(title=titulo, message=texto[:250], app_name="Monitor de vagas", timeout=15)
        return
    except Exception:
        pass
    if sys.platform == "darwin":
        t, m = json.dumps(titulo), json.dumps(texto[:250])
        subprocess.run(["osascript", "-e", f"display notification {m} with title {t} sound name \"Glass\""])
    elif sys.platform.startswith("linux"):
        subprocess.run(["notify-send", "-u", "critical", titulo, texto[:250]])
    elif sys.platform == "win32":
        t, m = titulo.replace("'", "''"), texto[:250].replace("'", "''")
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$n=New-Object System.Windows.Forms.NotifyIcon;"
            "$n.Icon=[System.Drawing.SystemIcons]::Information;$n.Visible=$true;"
            f"$n.ShowBalloonTip(15000,'{t}','{m}','Info');Start-Sleep 16;$n.Dispose()"
        )
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps])


def notificar_email(cfg: dict, assunto: str, corpo: str) -> None:
    usuario, senha = cfg.get("usuario"), cfg.get("senha")
    if not (usuario and senha):
        raise RuntimeError("defina EMAIL_USUARIO e EMAIL_SENHA (senha de app)")
    msg = MIMEText(corpo, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = assunto, usuario, cfg.get("destino") or usuario
    with smtplib.SMTP_SSL(cfg.get("servidor", "smtp.gmail.com"), int(cfg.get("porta", 465)), timeout=30) as s:
        s.login(usuario, senha)
        s.send_message(msg)


def notificar_whatsapp(cfg: dict, texto: str) -> None:
    numero, chave = cfg.get("numero"), cfg.get("apikey")
    if not (numero and chave):
        raise RuntimeError("defina WHATSAPP_NUMERO e CALLMEBOT_APIKEY")
    url = "https://api.callmebot.com/whatsapp.php?" + urllib.parse.urlencode(
        {"phone": numero, "text": texto, "apikey": chave}
    )
    with urllib.request.urlopen(url, timeout=30) as r:
        r.read()


def notificar_celular(cfg: dict, titulo: str, texto: str, link: str | None,
                      prioridade: int = 4, tags: list | None = None) -> None:
    """Push no iPhone/Android pelo app ntfy (ntfy.sh)."""
    topico = cfg.get("topico")
    if not topico:
        raise RuntimeError("defina NTFY_TOPICO")
    corpo = {"topic": topico, "title": titulo, "message": texto, "priority": prioridade, "tags": tags or ["briefcase"]}
    if link:
        corpo["click"] = link  # tocar na notificação abre a vaga
        corpo["actions"] = [{"action": "view", "label": "Abrir vaga", "url": link}]
    req = urllib.request.Request(
        cfg.get("servidor", "https://ntfy.sh"),
        data=json.dumps(corpo).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def avisar(cfg: dict, titulo: str, texto: str, link: str | None = None,
           prioridade: int = 4, tags: list | None = None) -> None:
    n = cfg.get("notificacoes", {})
    canais = [
        ("celular", lambda: notificar_celular(n["celular"], titulo, texto, link, prioridade, tags)),
        ("sistema", lambda: notificar_sistema(titulo, texto)),
        ("email", lambda: notificar_email(n["email"], titulo, texto)),
        ("whatsapp", lambda: notificar_whatsapp(n["whatsapp"], f"*{titulo}*\n{texto}")),
    ]
    for nome, enviar in canais:
        if n.get(nome, {}).get("ativo"):
            try:
                enviar()
            except Exception as e:
                log(f"Falha ao avisar por {nome}: {e}")


# ------------------------------------------------------------------- ciclo
def chave_vista(id_vaga) -> str:
    """IDs vistos ficam embaralhados (hash), para o repositório público não mostrar quais vagas foram vistas."""
    import hashlib
    sal = os.environ.get("PAINEL_SENHA", "") + os.environ.get("CURRICULO_TEXTO", "")[:50]
    return hashlib.sha256(f"{sal}|{id_vaga}".encode()).hexdigest()[:20]


def carregar_vistas() -> dict:
    if ARQ_VISTAS.exists():
        return json.loads(ARQ_VISTAS.read_text(encoding="utf-8"))
    return {}


def salvar_vistas(vistas: dict) -> None:
    limite = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    vistas = {k: v for k, v in vistas.items() if v >= limite}  # não deixa o arquivo crescer pra sempre
    ARQ_VISTAS.write_text(json.dumps(vistas, indent=0), encoding="utf-8")


ARQ_PAINEL = PASTA / "docs" / "dados.enc.json"
ITERACOES = 250_000


def _chave(usuario: str, senha: str, sal: bytes) -> bytes:
    import hashlib
    material = f"{usuario.strip().lower()}:{senha}".encode("utf-8")
    return hashlib.pbkdf2_hmac("sha256", material, sal, ITERACOES, 32)


def cifrar(dados: dict, usuario: str, senha: str, sal: bytes | None = None) -> dict:
    """AES-256-GCM com chave derivada do usuário+senha (PBKDF2). O painel decifra no navegador.
    O sal é mantido entre execuções para o "manter conectada" do painel continuar valendo."""
    import base64
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    sal, iv = sal or os.urandom(16), os.urandom(12)
    ct = AESGCM(_chave(usuario, senha, sal)).encrypt(iv, json.dumps(dados, ensure_ascii=False).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iter": ITERACOES, "salt": b(sal), "iv": b(iv), "ct": b(ct)}


def decifrar(pacote: dict, usuario: str, senha: str) -> dict:
    import base64
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    d = lambda k: base64.b64decode(pacote[k])
    claro = AESGCM(_chave(usuario, senha, d("salt"))).decrypt(d("iv"), d("ct"), None)
    return json.loads(claro)


TZ_BR = "America/Sao_Paulo"


def _tz():
    from zoneinfo import ZoneInfo
    return ZoneInfo(TZ_BR)


def credenciais() -> tuple[str, str]:
    return os.environ.get("PAINEL_USUARIO", "nicole"), os.environ.get("PAINEL_SENHA", "")


def url_do_painel() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        dono, nome = repo.split("/", 1)
        return f"https://{dono}.github.io/{nome}/"
    return ""


def carregar_painel() -> tuple[dict, bytes | None]:
    """Abre docs/dados.enc.json (vagas, marcações, ajustes, estatísticas)."""
    import base64
    usuario, senha = credenciais()
    if senha and ARQ_PAINEL.exists():
        try:
            pacote = json.loads(ARQ_PAINEL.read_text(encoding="utf-8"))
            return decifrar(pacote, usuario, senha), base64.b64decode(pacote["salt"])
        except Exception:
            log("Aviso: não consegui abrir o painel anterior (senha trocada?). Começando um novo.")
    return {"vagas": []}, None


def salvar_painel(painel: dict, sal: bytes | None) -> None:
    usuario, senha = credenciais()
    if not senha:
        log("Painel não atualizado: defina o segredo PAINEL_SENHA.")
        return
    ARQ_PAINEL.parent.mkdir(exist_ok=True)
    ARQ_PAINEL.write_text(json.dumps(cifrar(painel, usuario, senha, sal)), encoding="utf-8")


# ------------------------------------------------ sincronização com o painel
# O painel publica cada alteração (favorita, candidatura, ajustes...) num tópico do ntfy,
# criptografada com a mesma chave do painel. A cada ciclo o robô lê essas mensagens e
# guarda tudo em dados.enc.json, que todos os aparelhos leem.
def topico_sync(cfg: dict) -> str | None:
    base = cfg.get("notificacoes", {}).get("celular", {}).get("topico")
    return f"{base}-sync" if base else None


def ler_sync(painel: dict, sal: bytes | None, cfg: dict) -> int:
    import base64
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    topico = topico_sync(cfg)
    if not (topico and sal):
        return 0
    servidor = cfg.get("notificacoes", {}).get("celular", {}).get("servidor", "https://ntfy.sh")
    desde = painel.get("sync_ate") or "12h"
    try:
        with urllib.request.urlopen(f"{servidor}/{topico}/json?poll=1&since={desde}", timeout=30) as r:
            linhas = r.read().decode("utf-8").splitlines()
    except Exception as e:
        log(f"Sincronização indisponível agora: {e}")
        return 0
    usuario, senha = credenciais()
    aes = AESGCM(_chave(usuario, senha, sal))
    deltas = []
    for linha in linhas:
        try:
            msg = json.loads(linha)
            if msg.get("event") != "message":
                continue
            painel["sync_ate"] = msg["id"]
            env = json.loads(msg["message"])
            deltas.append(json.loads(aes.decrypt(base64.b64decode(env["iv"]), base64.b64decode(env["ct"]), None)))
        except Exception:
            continue  # mensagem que não é nossa ou corrompida
    aplicar_deltas(painel, deltas)
    return len(deltas)


def aplicar_deltas(painel: dict, deltas: list) -> None:
    marc = painel.setdefault("marcacoes", {})
    for d in sorted(deltas, key=lambda x: x.get("t", 0)):
        t = d.get("t", 0)
        if d.get("tipo") == "vaga" and d.get("id"):
            atual = marc.get(d["id"])
            if not atual or t >= atual.get("_t", 0):
                marc[d["id"]] = {**(d.get("dados") or {}), "_t": t}
        elif d.get("tipo") == "ajustes":
            if t >= (painel.get("ajustes") or {}).get("_t", 0):
                painel["ajustes"] = {**(d.get("dados") or {}), "_t": t}


# ---------------------------------------------- ajustes feitos pelo painel
AJUSTAVEIS = ["cargos", "palavras_chave", "nota_minima", "nota_quente", "resumo", "fontes",
              "lembrete_followup_dias", "resumo_diario", "resumo_semanal", "hora_resumo"]
FILTROS_AJUSTAVEIS = ["cidades", "aceitar_remoto", "aceitar_hibrido", "excluir_se_titulo_contiver"]


def config_efetiva(cfg: dict, painel: dict) -> dict:
    c = json.loads(json.dumps(cfg))
    a = painel.get("ajustes") or {}
    for k in AJUSTAVEIS:
        if k in a:
            c[k] = a[k]
    if "cargos" in a:  # no painel, "cargos" serve para buscar e para dar nota
        c["termos_de_busca"] = a["cargos"]
    for k in FILTROS_AJUSTAVEIS:
        if k in (a.get("filtros") or {}):
            c.setdefault("filtros", {})[k] = a["filtros"][k]
    return c


def config_publica(c: dict) -> dict:
    """O que o painel mostra na aba Ajustes (sem segredos)."""
    f = c.get("filtros", {})
    return {
        "cargos": c.get("cargos", []), "palavras_chave": c.get("palavras_chave", []),
        "nota_minima": c.get("nota_minima", 50), "nota_quente": c.get("nota_quente", 85),
        "resumo": c.get("resumo", ""), "lembrete_followup_dias": c.get("lembrete_followup_dias", 7),
        "resumo_diario": c.get("resumo_diario", True), "resumo_semanal": c.get("resumo_semanal", True),
        "hora_resumo": c.get("hora_resumo", 8), "fontes": c.get("fontes") or ["gupy", "solides"],
        "filtros": {k: f.get(k) for k in FILTROS_AJUSTAVEIS},
    }


# ------------------------------------------------- vagas no painel
def registrar_vagas(painel: dict, matches: list, agora: datetime, total_lidas: int, total_novas: int, c: dict) -> None:
    existentes = {v["id"] for v in painel["vagas"]}
    quente = c.get("nota_quente", 85)
    for nota, v, motivos in matches:
        if str(v["id"]) in existentes:
            continue
        painel["vagas"].append({
            "id": str(v["id"]),
            "titulo": v.get("name", ""),
            "empresa": empresa_da_vaga(v),
            "local": "Remoto" if eh_remota(v) else f"{v.get('city', '')}/{v.get('state', '')}".strip("/"),
            "modelo": v.get("workplaceType", ""),
            "fonte": v.get("fonte", "Gupy"),
            "link": link_da_vaga(v),
            "nota": nota,
            "quente": nota >= quente,
            "motivos": motivos,
            "publicada_em": v.get("publishedDate"),
            "encontrada_em": agora.isoformat(),
        })
    painel["vagas"] = sorted(painel["vagas"], key=lambda x: x["encontrada_em"], reverse=True)[:300]
    painel["atualizado_em"] = agora.isoformat()
    painel["ultima_leitura"] = total_lidas
    # Estatística diária (horário de Brasília) para o dashboard.
    dia = agora.astimezone(_tz()).strftime("%Y-%m-%d")
    dias = painel.setdefault("dias", {})
    d = dias.setdefault(dia, {"novas": 0, "matches": 0, "verificacoes": 0})
    d["novas"] += total_novas
    d["matches"] += len(matches)
    d["verificacoes"] += 1
    for k in sorted(dias)[:-400]:  # guarda ~13 meses
        del dias[k]


# ------------------------------------------------- lembretes e resumos
EM_ANDAMENTO = ("enviada", "triagem", "entrevista", "final", "proposta")


def _quando(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=_tz())
    except ValueError:
        return None


def _info(painel: dict, id_vaga: str, r: dict) -> dict:
    return r.get("vaga") or next((v for v in painel["vagas"] if v["id"] == id_vaga), {})


def lembretes(painel: dict, c: dict, agora: datetime) -> None:
    enviados = painel.setdefault("lembretes_enviados", {})
    dias_fu = int(c.get("lembrete_followup_dias", 7) or 0)
    for id_vaga, r in (painel.get("marcacoes") or {}).items():
        if r.get("status") != "candidatei":
            continue
        v = _info(painel, id_vaga, r)
        nome = f"{v.get('titulo', 'Vaga')} — {v.get('empresa', '')}"
        cand = _quando(r.get("candidatura_em"))
        chave = f"{id_vaga}:fu"
        if dias_fu and cand and r.get("etapa", "enviada") in ("enviada", "triagem") \
                and agora - cand >= timedelta(days=dias_fu) and chave not in enviados:
            avisar(c, "⏰ Hora do follow-up",
                   f"Faz {(agora - cand).days} dias da candidatura para {nome}, ainda sem avanço. "
                   "Vale mandar uma mensagem para o RH (o painel tem uma pronta).", v.get("link"), 4, ["alarm_clock"])
            enviados[chave] = agora.isoformat()
        ent = _quando(r.get("entrevista"))
        if ent and agora < ent:
            falta = ent - agora
            hora = ent.astimezone(_tz()).strftime("%d/%m às %H:%M")
            obs = f"\nAnotações: {r['obs'][:300]}" if r.get("obs") else ""
            if falta <= timedelta(hours=3) and f"{id_vaga}:{r['entrevista']}:dia" not in enviados:
                avisar(c, "📅 Entrevista daqui a pouco", f"{nome}\nHoje, {hora}.{obs}", v.get("link"), 5, ["calendar"])
                enviados[f"{id_vaga}:{r['entrevista']}:dia"] = agora.isoformat()
                enviados[f"{id_vaga}:{r['entrevista']}:vespera"] = agora.isoformat()
            elif falta <= timedelta(hours=24) and f"{id_vaga}:{r['entrevista']}:vespera" not in enviados:
                avisar(c, "📅 Entrevista amanhã", f"{nome}\n{hora}.{obs}", v.get("link"), 4, ["calendar"])
                enviados[f"{id_vaga}:{r['entrevista']}:vespera"] = agora.isoformat()


def resumos(painel: dict, c: dict, agora: datetime) -> None:
    local = agora.astimezone(_tz())
    if local.hour < int(c.get("hora_resumo", 8)):
        return
    enviados = painel.setdefault("resumos_enviados", {})
    hoje = local.strftime("%Y-%m-%d")
    marc = painel.get("marcacoes") or {}
    cand = [(k, r) for k, r in marc.items() if r.get("status") == "candidatei"]
    andamento = [x for x in cand if x[1].get("etapa", "enviada") in EM_ANDAMENTO]
    pendentes = [v for v in painel["vagas"] if not marc.get(v["id"], {}).get("status")]
    proximas = []
    for k, r in cand:
        ent = _quando(r.get("entrevista"))
        if ent and agora <= ent <= agora + timedelta(days=7):
            v = _info(painel, k, r)
            proximas.append(f"• {ent.astimezone(_tz()).strftime('%d/%m %H:%M')} — {v.get('titulo', '')} ({v.get('empresa', '')})")
    dias = painel.get("dias", {})
    link = url_do_painel() or None

    if c.get("resumo_diario", True) and enviados.get("diario") != hoje:
        ontem = (local - timedelta(days=1)).strftime("%Y-%m-%d")
        d = dias.get(ontem, {})
        texto = (f"Ontem: {d.get('matches', 0)} vagas com match ({d.get('novas', 0)} novas nos sites).\n"
                 f"Para ver no painel: {len(pendentes)}\n"
                 f"Candidaturas em andamento: {len(andamento)}")
        if proximas:
            texto += "\nEntrevistas nos próximos 7 dias:\n" + "\n".join(proximas)
        avisar(c, "☀️ Resumo do dia", texto, link, 3, ["sunny"])
        enviados["diario"] = hoje

    if c.get("resumo_semanal", True) and local.weekday() == 0 and enviados.get("semanal") != hoje:
        ultimos = [(local - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(1, 8)]
        m = sum(dias.get(x, {}).get("matches", 0) for x in ultimos)
        n = sum(dias.get(x, {}).get("novas", 0) for x in ultimos)
        feitas = sum(1 for _, r in cand if (_quando(r.get("candidatura_em")) or agora) >= agora - timedelta(days=7))
        etapas = Counter(r.get("etapa", "enviada") for _, r in cand)
        texto = (f"Últimos 7 dias: {m} vagas com match ({n} novas nos sites) e {feitas} candidaturas feitas.\n"
                 f"Em andamento: {len(andamento)} · Entrevistas: {etapas['entrevista'] + etapas['final']} · "
                 f"Propostas: {etapas['proposta']}")
        if proximas:
            texto += "\nPróximas entrevistas:\n" + "\n".join(proximas)
        avisar(c, "📊 Resumo da semana", texto, link, 3, ["bar_chart"])
        enviados["semanal"] = hoje


def um_ciclo(cfg_base: dict, vocab_cv: set[str], simular: Path | None = None) -> int:
    vistas = carregar_vistas()
    agora = datetime.now(timezone.utc)
    painel, sal = carregar_painel()
    recebidas = ler_sync(painel, sal, cfg_base)
    if recebidas:
        log(f"{recebidas} alterações recebidas do painel.")
    cfg = config_efetiva(cfg_base, painel)
    corte = agora - timedelta(days=cfg.get("max_dias_publicacao", 2))
    filtros = cfg.get("filtros", {})

    vagas: dict[str, dict] = {}
    if simular:
        for v in json.loads(simular.read_text(encoding="utf-8")).get("data", []):
            vagas[str(v["id"])] = v
    else:
        fontes = cfg.get("fontes") or ["gupy", "solides"]
        buscadores = [(n, f) for n, f in (("gupy", buscar_gupy), ("solides", buscar_solides)) if n in fontes]
        for termo in cfg.get("termos_de_busca") or cfg.get("cargos", []):
            for nome, buscar in buscadores:
                try:
                    for v in buscar(termo):
                        vagas[str(v["id"])] = v
                except Exception as e:
                    log(f"Erro numa busca ({nome}): {e}" if DISCRETO else f"Erro buscando '{termo}' em {nome}: {e}")
                time.sleep(1)  # gentil com os sites

    novas = [v for k, v in vagas.items() if chave_vista(k) not in vistas]
    matches, cont, melhores = [], Counter(), []
    for v in novas:
        vistas[chave_vista(v["id"])] = agora.isoformat()
        data = publicada_em(v)
        if data and data < corte:
            cont["antigas"] += 1
            continue
        if not passa_filtros(v, filtros):
            cont["fora dos filtros"] += 1
            continue
        nota, motivos = avaliar(v, cfg, vocab_cv)
        melhores.append((nota, v.get("name", "")))
        if nota >= cfg.get("nota_minima", 50):
            matches.append((nota, v, motivos))
        else:
            cont["nota baixa"] += 1
    if cont:
        log("Descartadas: " + ", ".join(f"{k}={n}" for k, n in cont.items()))
    for nota, nome in sorted(melhores, reverse=True)[:5]:
        log(f"  maiores notas: {nota}%" + ("" if DISCRETO else f" {nome}"))

    matches.sort(key=lambda x: x[0], reverse=True)
    maximo = cfg.get("max_avisos_por_ciclo", 10)
    quente = cfg.get("nota_quente", 85)
    for nota, v, motivos in matches[:maximo]:
        local = "Remoto" if eh_remota(v) else f"{v.get('city', '')}/{v.get('state', '')}".strip("/")
        eh_quente = nota >= quente
        titulo = f"{'🔥 Vaga quente' if eh_quente else 'Vaga'} {nota}% - {v.get('name', '')}"
        texto = (
            f"{empresa_da_vaga(v)} - {local} · via {v.get('fonte', 'Gupy')}\n"
            f"{link_da_vaga(v)}\n"
            + "\n".join(f"- {m}" for m in motivos)
        )
        log(f"MATCH {nota}%" + ("" if DISCRETO else f": {v.get('name')} | {link_da_vaga(v)}"))
        avisar(cfg, titulo, texto, link_da_vaga(v), 5 if eh_quente else 4, ["fire"] if eh_quente else ["briefcase"])
    if len(matches) > maximo:
        avisar(cfg, "Mais vagas com match", f"Outras {len(matches) - maximo} vagas passaram da nota mínima.",
               url_do_painel() or None)

    salvar_vistas(vistas)
    registrar_vagas(painel, matches, agora, len(vagas), len(novas), cfg)
    lembretes(painel, cfg, agora)
    resumos(painel, cfg, agora)
    painel["config"] = config_publica(cfg)
    painel["sync_topico"] = topico_sync(cfg_base)
    salvar_painel(painel, sal)
    log(f"{len(vagas)} vagas lidas, {len(novas)} novas, {len(matches)} com match.")
    return len(matches)


def main() -> None:
    ap = argparse.ArgumentParser(description="Monitor de vagas Gupy")
    ap.add_argument("--config", default=str(PASTA / "config.json"))
    ap.add_argument("--uma-vez", action="store_true", help="roda um ciclo e sai")
    ap.add_argument("--testar-notificacao", action="store_true")
    ap.add_argument("--simular", help="arquivo JSON local no formato da Gupy (para testes)")
    args = ap.parse_args()

    cfg = carregar_config(Path(args.config))

    if args.testar_notificacao:
        avisar(cfg, "Teste do monitor de vagas", "Se você recebeu isto, as notificações estão funcionando.")
        log("Notificação de teste enviada pelos canais ativos.")
        return

    # Na nuvem o currículo vem do segredo CURRICULO_TEXTO (não fica público no repositório).
    texto_cv = os.environ.get("CURRICULO_TEXTO", "").strip()
    if not texto_cv:
        cv_path = Path(cfg.get("curriculo", "curriculo.pdf"))
        if not cv_path.is_absolute():
            cv_path = PASTA / cv_path
        if cv_path.exists():
            texto_cv = ler_curriculo(cv_path)
        else:
            log("Aviso: sem currículo; a nota usa só cargos e palavras-chave do config.json.")
    vocab_cv = perfil_do_curriculo(texto_cv)
    log("Perfil carregado. Monitorando..." if DISCRETO else f"Currículo lido ({len(vocab_cv)} termos). Monitorando...")

    simular = Path(args.simular) if args.simular else None
    if args.uma_vez or simular:
        um_ciclo(cfg, vocab_cv, simular)
        return

    intervalo = max(5, int(cfg.get("intervalo_minutos", 15)))
    while True:
        try:
            um_ciclo(cfg, vocab_cv)
        except Exception as e:
            log(f"Erro no ciclo: {e}")
        time.sleep(intervalo * 60)


if __name__ == "__main__":
    main()
