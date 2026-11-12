# 🎮 PS4 Games Downloader & Installer Bot (com Kitsune)

Automação completa para solicitar jogos de PS4 via Telegram (ou CLI), buscar no catálogo dlpsgame.com, selecionar a melhor versão (priorizando idioma PT-BR e servidor Akirabox), resolver links de download pelo navegador (via Kitsune MCP), baixar para o HDD com `aria2c`, extrair arquivos compactados e instalar remotamente no PS4 com o `DirectPackageInstaller`.

---

## 🛠️ Como Funciona o Fluxo

1. **Pedido**: Você envia o nome do jogo no Telegram (ex: `Bloodborne`).
2. **Busca no Catálogo**: O bot pesquisa no dlpsgame.com e obtém os dados do jogo.
3. **Análise com LLM (Totalmente Desacoplada)**: A IA analisa as opções e seleciona automaticamente a versão ideal:
   * 1º Prioridade: Voz/Dublagem em Português.
   * 2º Prioridade: Legendas em Português (USA > EUR).
   * Servidor: Preferência absoluta para **Akirabox**.
   * Identifica links de Jogo Base, Update oficial e DLCs, além da senha dos arquivos.
4. **Resolução de Link com Kitsune**: O bot abre uma aba em segundo plano no seu navegador preferido (via Kitsune MCP), onde os scripts do Akirabox geram a URL direta do CDN.
5. **Download em Alta Velocidade**: O `aria2c` baixa os pacotes diretamente para a pasta configurada no `.env` (padrão: `/mnt/HDD/Downloads/PS4`, economizando o espaço do sistema).
   * Ordem de tentativas: `aria2c` com 8 conexões (cabeçalhos de navegador, retomada pelo arquivo `.aria2`) → se falhar sem progresso, uma sonda com `curl` separa link expirado de recusa ao aria2c → `aria2c` de novo na URL final dos redirects → `curl` (1 conexão, com retomada) como último recurso.
   * Akirabox: o gateway (`akirabox.com/download/...`) redireciona para uma URL assinada do CDN (`download.akirabox.com`). Se o próprio aria2c segue esse redirect, o CDN responde 403; a URL obtida pelo `curl` funciona. Por isso o `curl` resolve o redirect antes e o aria2c (8 conexões) começa direto no CDN.
   * O status HTTP real de cada falha do aria2c aparece no log (`código 22 (HTTP 403)`). Um novo link do Akirabox só é resolvido quando o servidor recusa o link também para o `curl`.
   * Testes: `python3 -m unittest discover -s tests` (requer `aria2c` e `curl`).
   * Diagnóstico de recusas (403/429): `python3 scripts/diagnostico_akirabox.py "<URL da página>" --browser-ua "<navigator.userAgent do Zen>"` mostra o que o servidor responde a cada combinação de ferramenta, User-Agent e cookies, sem baixar o arquivo. Os logs mascaram tokens e cookies.
6. **Descompactação Inteligente**: Sevier em `.rar` (inclusive multi-partes) ou `.zip`, o bot extrai com a senha correta e remove os arquivos compactados para liberar disco.
7. **Instalação no PS4**: O bot checa se o console está ligado e dispara a instalação sequencialmente (Base ➔ Update ➔ DLCs) através do `DirectPackageInstaller.Desktop`. Se o PS4 estiver desligado, ele notifica no Telegram e aguarda você ligá-lo com um botão interativo!

---

## 📝 Logs de Execução

Cada solicitação (via Telegram ou CLI) gera um arquivo de log próprio em `logs/`:
```
logs/Bloodborne-21-11-2026-19-37-12.log
```

O log reúme, em ordem cronológica:

* Contexto do ambiente (console, firmware, LLM, rede, espaço livre no HDD);
* Busca no catálogo e páginas candidatas carregadas;
* Postagens candidatas formatadas (blocos por versão, com links por tipo e Akirabox primeiro), tamanho do prompt enviado à LLM (o texto das instruções não é gravado) e a resposta bruta recebida;
* Versão, update e DLCs escolhidos, com as justificativas da IA;
* URLs originais e links diretos resolvidos via Kitsune/Zen Browser;
* Comandos executados (`aria2c`, `unrar`/`7z`, DirectPackageInstaller);
* Tempo de download, extração e envio dos PKGs;
* Stacktrace completo em caso de erro;
* Resultado final e tempo total da solicitação.

O diretório e o nível dos logs podem ser alterados no `.env`:

```bash
LOGS_DIR=logs
LOG_LEVEL=INFO
```

---

## 🤖 Provedores de LLM Suportados (Totalmente Configurável)

Você pode trocar de provedor apenas alterando as variáveis no `.env`:

| Provedor | Custo / Plano | Configuração no `.env` |
| :--- | :--- | :--- |
| **Google Gemini** (Padrão) | Gratuito no AI Studio | `LLM_PROVIDER=gemini`<br>`LLM_API_KEY=sua_chave`<br>`LLM_MODEL=gemini-3.8-flash` |
| **Kilo AI Gateway** | Créditos ou modelos `:free` | `LLM_PROVIDER=kilo`<br>`KILO_API_KEY=sua_chave`<br>`LLM_MODEL=particle-ai/particle-1:free` |
| **Groq Cloud** | Gratuito e Ultra Rápido | `LLM_PROVIDER=groq`<br>`LLM_API_KEY=sua_chave`<br>`LLM_MODEL=llama-3.3-70b-versatile` |
| **OpenRouter** | Gratuito (modelos `:free`) | `LLM_PROVIDER=openrouter`<br>`LLM_API_KEY=sua_chave`<br>`LLM_MODEL=meta-llama/llama-3.3-70b-instruct:free` |
| **Ollama** | 100% Local / Offline | `LLM_PROVIDER=ollama`<br>`LLM_MODEL=qwen2.5:latest` |
| **DeepSeek** | Pago / Baixíssimo Custo | `LLM_PROVIDER=deepseek`<br>`LLM_API_KEY=sua_chave`<br>`LLM_MODEL=deepseek-chat` |
| **Custom / vLLM** | Personalizado | `LLM_PROVIDER=custom`<br>`LLM_BASE_URL=http://localhost:8000/v1` |

É possível configurar uma cadeia de fallback entre modelos do mesmo provedor:

```bash
LLM_MODEL=particle-ai/particle-1:free
LLM_FALLBACK_MODELS=reflection/beam-free,kilo-auto/free
```

---

## 🚀 Instalação e Uso

### 1. Pré-requisitos
* `aria2c`, `curl`, `unrar`, `7z` (instalados no sistema)
* **Navegador** em execução com a extensão Kitsune (funciona com qualquer navegador baseado em Firefox, ex: Zen Browser, Floorp, etc.)
* `DirectPackageInstaller.Desktop` instalado na máquina

### 1.1 Ambiente Python
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Caminho do DirectPackageInstaller
O bot precisa saber onde está o executável `DirectPackageInstaller.Desktop`. Você pode configurar no `.env` a variável `DIRECT_PACKAGE_INSTALLER_PATH`.

* **Instalação normal**: Caminho padrão costuma ser `~/Documentos/DirectPackageInstaller/DirectPackageInstaller.Desktop`
* **Flatpak**: Se instalado via Flatpak, o caminho costuma ser algo como `/var/lib/flatpak/app/com.directpackageinstaller.Desktop/...` ou use `flatpak run com.directpackageinstaller.Desktop` como caminho

Para encontrar o seu, rode:
```bash
find / -name "DirectPackageInstaller.Desktop" 2>/dev/null
```

### 3. Configurar o `.env`
Edite o arquivo `/home/veli/Projects/ps4-games-downloader/.env`:
```bash
cp .env.example .env
nano .env
```

### 4. Como Executar

#### Modo Bot do Telegram:
```bash
cd /home/veli/Projects/ps4-games-downloader
.venv/bin/python main.py --bot
```

#### Modo Terminal / CLI (para testes rápidos):
```bash
cd /home/veli/Projects/ps4-games-downloader
.venv/bin/python main.py "Bloodborne"
```

---

## ⚙️ Rodando como Serviço em Segundo Plano (Opcional)

Se quiser que o bot inicie automaticamente com o computador, crie um serviço de usuário do systemd:

```ini
# ~/.config/systemd/user/ps4-downloader.service
[Unit]
Description=PS4 Game Downloader Telegram Bot
After=network.target

[Service]
Type=simple
WorkingDirectory=/home/veli/Projects/ps4-games-downloader
ExecStart=/home/veli/Projects/ps4-games-downloader/.venv/bin/python /home/veli/Projects/ps4-games-downloader/main.py --bot
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

Ative com:
```bash
systemctl --user daemon-reload
systemctl --user enable --now ps4-downloader.service
```

---

## ⚠️ Dependência do Kitsune

Esta branch exige que um navegador esteja **aberto** com a extensão **Kitsune** instalada e funcionando. O navegador pode ser o Zen Browser, Floorp ou qualquer outro baseado em Firefox que aceite a extensão. O bot se comunica com o navegador através do protocolo MCP do Kitsune para ler páginas e resolver links do Akirabox.

Se você não quiser depender de navegador aberto nem de extensão, use a branch `remover-kitsune`, que resolve o Turnstile do Akirabox com um Chrome próprio via patchright.
