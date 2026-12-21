# Minhas Vagas — monitor de vagas Gupy

Painel: https://gridmotors.github.io/monitor-vagas/

O sistema tem três partes:

- **Back-end** (`monitor_vagas.py`, roda no GitHub Actions a cada 15 min): busca vagas novas no
  portal público da Gupy, dá uma nota de 0 a 100 comparando cada vaga com o seu currículo e
  grava as que passam da nota mínima em `docs/vagas.json`.
- **Notificação push** no iPhone/Android pelo app **ntfy**. Tocar no aviso abre a vaga.
- **Front-end** (`docs/`, publicado no GitHub Pages): o app "Minhas Vagas", com a lista de
  matches, a nota, os motivos e os botões *Candidatei* e *Descartar*. Pode ser adicionado à
  Tela de Início do celular.

## Privacidade
- O currículo (`CURRICULO_TEXTO`) e o perfil de busca (`CONFIG_JSON`) ficam em segredos do GitHub, fora do código.
- As vagas encontradas ficam em `docs/dados.enc.json`, criptografadas (AES-256-GCM) com usuário + senha do painel.
  Só abrem no navegador, com o login certo.
- A lista de vagas já vistas guarda só códigos embaralhados (hash).

## Segredos (Settings → Secrets and variables → Actions)
| Segredo | Para quê |
|---|---|
| `CONFIG_JSON` | perfil de busca (formato de `config.exemplo.json`) |
| `CURRICULO_TEXTO` | vocabulário do currículo |
| `PAINEL_SENHA` | senha do painel (usuário: `nicole`) |
| `NTFY_TOPICO` | tópico do push no celular |
| `EMAIL_*`, `WHATSAPP_NUMERO`, `CALLMEBOT_APIKEY` | opcionais |

## Como a nota é calculada
| Parte | Peso |
|---|---|
| Um dos `cargos` aparece no título | 40 |
| `palavras_chave` aparecem na vaga | até 40 |
| Vocabulário da vaga presente no currículo | até 20 |

Ajuste `cargos`, `palavras_chave`, `filtros` e `nota_minima` no `config.json`.

## Rodar na hora
Aba **Actions → Monitor de vagas → Run workflow**.

## Observação
Usa o endpoint público do portal da Gupy (a API oficial é só para empresas). Se a Gupy
mudar esse endpoint, o erro aparece na aba Actions.
