# PS4 Games Downloader

Bot de Telegram (e CLI) que automatiza o caminho completo de um jogo de PS4: **busca no catálogo → escolha da melhor versão por LLM → resolução dos links → download → extração → instalação remota no console**.

Você manda o nome do jogo (ex.: `Bloodborne`) e o resto acontece sozinho, com progresso e fila de downloads no próprio chat.

> **Aviso:** o projeto automatiza ferramentas de download e instalação; o conteúdo baixado e o uso dele são de responsabilidade de quem o executa. Use apenas com jogos que você tem direito de usar e respeitando a lei do seu país.

## Sumário

- [Como funciona](#como-funciona)
- [Requisitos](#requisitos)
- [Instalação](#instalação)
- [Configuração](#configuração)
- [Uso](#uso)
- [Provedores de LLM](#provedores-de-llm)
- [Estratégia de download](#estratégia-de-download)
- [Logs](#logs)
- [Testes e diagnóstico](#testes-e-diagnóstico)
- [Estrutura do projeto](#estrutura-do-projeto)
- [Solução de problemas](#solução-de-problemas)
- [Licença](#licença)

## Como funciona

```mermaid
flowchart LR
    A[Pedido<br/>Telegram / CLI] --> B[Busca no catálogo]
    B --> C[LLM escolhe versão,<br/>update e DLCs]
    C --> D[Resolve links<br/>Akirabox / 1fichier / encurtados]
    D --> E[Download<br/>aria2c / curl / 1fichier-dl]
    E --> F[Extração<br/>unrar / 7z]
    F --> G[Instalação no PS4<br/>DirectPackageInstaller]
```

1. **Busca**: pesquisa o jogo no catálogo (`catalog.py`), com variações da consulta e resultados ordenados por relevância.
2. **Curadoria por LLM**: `candidates.py` formata as postagens candidatas em blocos por versão e `llm_parser.py` pede ao modelo a escolha, nesta ordem de prioridade:
   1. dublagem no **idioma preferido**;
   2. legenda no idioma preferido;
   3. desempate pela **região preferida** (e pela edição mais completa);
   4. servidor **Akirabox**.

   O idioma e a ordem das regiões vêm de `PREFERRED_LANGUAGE` e `PREFERRED_REGIONS` no `config.py` (veja [Idioma e região](#idioma-e-região)). O modelo também devolve o update mais adequado ao seu console/firmware, as DLCs e a senha dos arquivos de cada versão.
3. **Resolução de links** (`resolver.py`): converte as páginas em URLs diretas.
   - **Kitsune primeiro**: com `USE_KITSUNE = True` no `config.py` (padrão), o bot tenta resolver pelo navegador aberto com a extensão Kitsune. Se o Kitsune der erro (por exemplo, navegador fechado), cai automaticamente no método sem navegador abaixo.
   - Método sem navegador, para Akirabox: HTTP direto; quando a página só libera o link depois do Cloudflare Turnstile, abre um Chromium real via [patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) (`turnstile_solver.py`). Pastas (`/folder`) são expandidas em um link por arquivo.
   - Links encurtados de agregadores: resolvidos por HTTP (`fastforward.py`).
   - 1fichier: usa o engine do [1fichier-dl-cli](https://github.com/Mathesu-veLi/1fichier-dl) (opcional).
4. **Download** (`downloader.py`, `item_downloader.py`): veja [Estratégia de download](#estratégia-de-download).
5. **Extração** (`extractor.py`): descompacta `.rar` (inclusive multi-partes), `.zip` e `.7z` com a senha informada pela LLM e apaga os compactados para liberar disco.
6. **Instalação** (`ps4_installer.py`): antes de enviar, `pkg_verify.py` confere cada `.pkg` (cabeçalho, download completo e, opcionalmente, SHA-256); depois confere se o PS4 está online e envia Base → Update → DLCs ao `DirectPackageInstaller.Desktop`. Se o console estiver desligado, o bot avisa no Telegram e espera você ligá-lo por um botão.

Pacotes `.pkg` já baixados por completo na pasta do jogo são pulados; downloads interrompidos (arquivos `.aria2` / `.unfinished`) são retomados.

## Requisitos

**Sistema (Linux):**

| Programa | Para quê |
| :--- | :--- |
| `aria2c`, `curl` | download dos pacotes |
| `unrar`, `7z` | extração |
| Python 3.10+ | execução (`venv` recomendado) |
| Navegador Firefox-based (Zen, Floorp...) com a extensão Kitsune *(opcional)* | primeira opção para resolver links; sem ele o bot usa o método sem navegador |
| Chromium do patchright (`patchright install chromium`) | Turnstile do Akirabox no método sem navegador |
| `Xvfb` *(opcional)* | esconder a janela do Chromium durante o Turnstile |
| [DirectPackageInstaller](https://github.com/marcussacana/DirectPackageInstaller) | instalação remota no PS4 |
| [1fichier-dl-cli](https://github.com/Mathesu-veLi/1fichier-dl) *(opcional)* | links do 1fichier |

**Contas e console:**

- Token de um bot do Telegram (via [@BotFather](https://t.me/BotFather));
- chave de API de um [provedor de LLM](#provedores-de-llm) (ou Ollama local);
- PS4 com *homebrew enabler* e o DirectPackageInstaller acessível na rede local.

## Instalação

```bash
git clone <url-do-repositorio> ps4-games-downloader
cd ps4-games-downloader

python3 -m venv .venv
source .venv/bin/activate
pip install -e .
patchright install chromium   # navegador usado no Turnstile do Akirabox

cp .env.example .env
```

Para o 1fichier (opcional):

```bash
git clone https://github.com/Mathesu-veLi/1fichier-dl.git ~/Projects/1fichier-dl-cli
```

## Configuração

A configuração é dividida em dois lugares:

- **`.env`** — segredos e dados específicos da sua máquina, como IP e diretórios (nunca versionado; modelo em `.env.example`);
- **`config.py`** — preferências e valores do projeto (console, idioma, LLM, limites).

### `.env`

| Variável | Descrição |
| :--- | :--- |
| `TELEGRAM_BOT_TOKEN` | token do bot |
| `TELEGRAM_ALLOWED_USERS` | IDs autorizados, separados por vírgula. **Vazio = qualquer pessoa pode usar o bot**; preencha sempre |
| `LLM_API_KEY` | chave do provedor de LLM |
| `PS4_IP` | IP do PS4 na rede local (**obrigatório**) |
| `PC_IP` | IP do PC que roda o bot (vazio = detectado automaticamente) |
| `DOWNLOAD_DIR` | pasta de download (padrão: `downloads/` do projeto) |
| `DIRECT_PACKAGE_INSTALLER_PATH` | executável do `DirectPackageInstaller.Desktop` (**obrigatório**) |
| `FICHIER_DL_CLI_DIR` | clone do 1fichier-dl-cli (opcional; padrão `~/Projects/1fichier-dl-cli`) |

Caminhos aceitam `~`. Não há senha global para arquivos: cada arquivo usa a senha descrita na própria página do jogo, que a LLM extrai.

### `config.py`

| Grupo | Principais opções |
| :--- | :--- |
| Console | `PS4_MODEL`, `PS4_PORT`, `PS4_FIRMWARE`, `PS4_HEN_VERSION`, `DPI_PORT` |
| Idioma e região | `PREFERRED_LANGUAGE`, `PREFERRED_REGIONS` |
| Armazenamento | `MIN_FREE_SPACE_GB`, `VERIFY_PKG_HASH` |
| Download | `ARIA2C_MAX_CONNECTIONS`, `ARIA2C_SPLIT` |
| Resolução de links | `USE_KITSUNE` |
| LLM | `LLM_PROVIDER`, `LLM_MODEL`, `LLM_BASE_URL`, `LLM_FALLBACK_MODELS` |
| Logs | `LOGS_DIR`, `LOG_LEVEL` |

Os parâmetros do Turnstile (Chromium visível em display virtual, perfil em `.browser-profile/`, 60 s de timeout) e do 1fichier-dl (sem proxy, sem sobrescrever) ficam fixos no código, porque não há motivo para ajustá-los por usuário.

### Idioma e região

```python
# config.py
PREFERRED_LANGUAGE = "Português (PT-BR)"   # texto livre: "Inglês", "Espanhol", "Japonês"...
PREFERRED_REGIONS = [Region.USA, Region.EUR, Region.JPN, Region.ASIA]  # a primeira é a preferida
```

Os dois valores entram direto no prompt da LLM, então valem para dublagem, legendas e desempate de região. Exemplo para quem prefere versões japonesas: `PREFERRED_REGIONS = [Region.JPN, Region.ASIA, Region.USA, Region.EUR]`.

### `USE_KITSUNE`

`True` (padrão) tenta o Kitsune primeiro; se ele falhar (por exemplo, com o navegador fechado), o bot usa o método sem navegador. `False` vai direto ao método sem navegador. Está no `config.py` porque não é um segredo.

Defina ao menos `PS4_IP` e `DIRECT_PACKAGE_INSTALLER_PATH` no `.env` e ajuste `PS4_MODEL` e `PS4_FIRMWARE` no `config.py`. Para achar o instalador:

```bash
find / -name "DirectPackageInstaller.Desktop" 2>/dev/null
```

Ao iniciar, o programa valida os binários do sistema e os caminhos configurados e lista o que estiver faltando.

## Uso

### Bot do Telegram

```bash
./start_bot.sh     # inicia em segundo plano (PID em bot.pid, saída em bot.log)
./stop_bot.sh      # para o bot e os downloads em andamento deste projeto
```

Ou em primeiro plano:

```bash
.venv/bin/python main.py --bot
```

Os comandos são registrados no menu "/" do Telegram automaticamente ao iniciar.

| Comando | Ação |
| :--- | :--- |
| *(texto livre)* | nome do jogo a baixar e instalar |
| `/fila` | pedido em andamento e pedidos aguardando |
| `/cancelar` | cancela seus pedidos (interrompe o download atual e remove os da fila) |
| `/status` | conexão com o PS4 e espaço livre no destino |
| `/ps4` | só verifica se o PS4 está online |
| `/espaco` | espaço livre em disco e o mínimo exigido |
| `/start`, `/ajuda`, `/help` | instruções e lista de comandos |

**Fila e espaço:** os pedidos são processados um por vez, na ordem de chegada; quem pede com outro download em andamento recebe a posição na fila. Antes de aceitar (e de começar) um pedido, o bot confere se há pelo menos `MIN_FREE_SPACE_GB` livres em `DOWNLOAD_DIR`.

**Avisos:** ao terminar os downloads de um jogo o bot envia uma mensagem nova, que gera notificação no celular. O botão "Cancelar download" também interrompe a instalação no PS4.

### CLI

```bash
.venv/bin/python main.py "Bloodborne"
```

### Serviço systemd (opcional)

```ini
# ~/.config/systemd/user/ps4-downloader.service
[Unit]
Description=PS4 Games Downloader (bot do Telegram)
After=network-online.target

[Service]
WorkingDirectory=%h/Projects/ps4-games-downloader
ExecStart=%h/Projects/ps4-games-downloader/.venv/bin/python main.py --bot
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now ps4-downloader
```

## Provedores de LLM

Defina `LLM_PROVIDER` em `config.py` (e a chave em `LLM_API_KEY`, no `.env`):

| `LLM_PROVIDER` | Observação |
| :--- | :--- |
| `gemini` | Google AI Studio (camada gratuita) |
| `kilo` | Kilo AI Gateway (autentica com cabeçalho `X-API-Key`); padrão do projeto |
| `groq` | Groq Cloud |
| `openrouter` | OpenRouter (modelos `:free`) |
| `ollama` | 100% local, sem chave |
| `deepseek` | DeepSeek |
| *(outro)* | qualquer API compatível com OpenAI via `LLM_BASE_URL` |

`LLM_FALLBACK_MODELS` define uma cadeia de modelos alternativos do mesmo provedor, usada quando o principal falha.

## Estratégia de download

Pacotes de PS4 costumam passar de 40 GB, então o foco é velocidade e retomada:

1. **`aria2c` com 8 conexões**, cabeçalhos de navegador e retomada pelo arquivo `.aria2`.
2. Se falhar sem progresso, uma sonda com **`curl`** separa *link expirado* de *recusa ao aria2c*.
3. Nova tentativa do `aria2c` direto na URL final dos redirects.
4. **`curl`** (1 conexão, com retomada) como último recurso.

Detalhes que importam:

- **Akirabox**: o gateway (`akirabox.com/download/...`) redireciona para uma URL assinada no CDN. Se o próprio aria2c segue esse redirect, o CDN responde 403; por isso o `curl` resolve o redirect antes e o aria2c começa direto no CDN.
- O status HTTP real de cada falha aparece no log (`código 22 (HTTP 403)`). Um link novo só é pedido quando o servidor recusa o link também para o `curl`.
- Tokens e cookies são mascarados nos logs.

## Logs

Cada pedido gera um arquivo em `logs/`:

```
logs/Bloodborne-21-11-2026-19-37-12.log
```

Em ordem cronológica, ele registra: contexto do ambiente (console, firmware, LLM, rede, espaço livre), busca e páginas candidatas, postagens formatadas enviadas à LLM (só o tamanho do prompt é gravado) e a resposta bruta, versão/update/DLCs escolhidos com justificativas, URLs resolvidas, comandos executados, tempos de cada etapa, stacktrace em caso de erro e o resultado final.

## Testes e diagnóstico

```bash
python3 -m unittest discover -s tests
```

A suíte (184 testes) usa dublês para rede, navegador, Kitsune, Telegram e 1fichier-dl. Os testes que dependem de `aria2c` e `curl` são ignorados quando eles não estão instalados.

O lint usa o [ruff](https://docs.astral.sh/ruff/) (configurado no `pyproject.toml`):

```bash
pip install -e ".[dev]"
ruff check .
```

O workflow `.github/workflows/ci.yml` roda o ruff e os testes a cada push e pull request.

Para entender recusas (403/429) sem baixar o arquivo:

```bash
python3 scripts/diagnostico_akirabox.py "<URL da página do Akirabox>" \
    --browser-ua "<navigator.userAgent do seu navegador>"

python3 scripts/diagnostico_akirabox.py --direct-url "<link direto>" [--cookie nome=valor]
```

O script mostra a resposta do servidor para cada combinação de ferramenta, User-Agent e cookies.

## Estrutura do projeto

```
main.py                  ponto de entrada (CLI e --bot)
bot.py                   bot do Telegram: comandos, progresso, notificações
job_queue.py             fila FIFO de pedidos e cancelamento
catalog.py               busca no catálogo
candidates.py            formatação das postagens candidatas
llm_parser.py            provedores de LLM e escolha da versão
resolver.py              resolução de links (Akirabox, 1fichier, encurtados)
turnstile_solver.py      Turnstile via Chromium real (patchright), usado no método sem navegador
fastforward.py           resolução HTTP de links encurtados
downloader.py            aria2c / curl, sondas e retomada
fichier_downloader.py    engine do 1fichier-dl-cli
item_downloader.py       download de itens compartilhado entre bot e CLI
extractor.py             unrar / 7z
ps4_installer.py         DirectPackageInstaller e checagem do PS4
pkg_verify.py            verificação do .pkg antes do envio
logger_utils.py          logs por solicitação, com máscara de segredos
telegram_utils.py        escape de Markdown e edição tolerante a falhas
config.py                preferências do projeto (lê o .env)
pyproject.toml           dependências diretas e configuração do ruff
.github/workflows/       CI (ruff e testes)
scripts/                 ferramentas de diagnóstico
tests/                   testes automatizados
start_bot.sh stop_bot.sh controle do bot em segundo plano
```

## Solução de problemas

| Sintoma | O que verificar |
| :--- | :--- |
| `Ambiente não está preparado` ao iniciar | instale o binário citado ou corrija o caminho em `config.py` |
| HTTP 403 no download | rode `scripts/diagnostico_akirabox.py`; link expirado e bloqueio de IP têm sinais diferentes no log |
| `Kitsune falhou ... Tentando método sem navegador` no log | esperado quando o navegador não está aberto; abra-o com a extensão para usar o Kitsune ou defina `USE_KITSUNE = False` no `config.py` |
| Turnstile não passa | confirme que rodou `patchright install chromium` e, no Linux, o `Xvfb` (a janela abre em um display virtual); veja os arquivos `akirabox-turnstile-*` salvos em `logs/` |
| `Espaço insuficiente` ao pedir um jogo | libere espaço em `DOWNLOAD_DIR` ou ajuste `MIN_FREE_SPACE_GB` |
| `O arquivo não passou na verificação` | o `.pkg` está incompleto ou corrompido: apague-o da pasta do jogo e peça de novo |
| `PS4_IP não configurado` ao iniciar | defina `PS4_IP` no `.env` |
| PS4 não recebe o pacote | `/status` no bot; confira `PS4_IP`, `PS4_PORT` e o DirectPackageInstaller |

## Licença

Distribuído sob a licença descrita em [LICENSE](LICENSE).
