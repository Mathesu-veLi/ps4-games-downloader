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
4. **Resolução de Link com Kitsune (com fallback)**: O bot tenta primeiro pelo navegador via Kitsune MCP. Se o Kitsune não estiver disponível (ex.: navegador não aberto), cai automaticamente no método sem navegador (HTTP direto + Chrome via patchright para o Turnstile do Akirabox). Controlado por `USE_KITSUNE` no `.env`.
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

Instale no sistema antes de usar:

* `aria2c`, `curl`, `unrar`, `7z` (disponíveis no gerenciador de pacotes da sua distro)
* **Navegador** em execução com a extensão **Kitsune** (funciona com Zen Browser, Floorp ou qualquer Firefox-based). Necessário apenas quando `USE_KITSUNE=true` (padrão). Quando `USE_KITSUNE=false`, o bot usa o método sem navegador: Google Chrome + `patchright` (e `Xvfb` no Linux para esconder a janela).
* `DirectPackageInstaller.Desktop` instalado na máquina
* (Opcional) Clone do [1fichier-dl-cli](https://github.com/Mathesu-veLi/1fichier-dl.git) para baixar links 1fichier sem depender do navegador.
* Uma chave de API de um provedor LLM (Gemini, Kilo, Groq, OpenRouter, Ollama, DeepSeek ou outro compatível com OpenAI).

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
```bash
cp .env.example .env
nano .env
```
Preencha pelo menos `TELEGRAM_BOT_TOKEN`, `LLM_API_KEY` (ou a chave do provedor escolhido), `PS4_IP`, `PC_IP`, `DIRECT_PACKAGE_INSTALLER_PATH` e revise `DOWNLOAD_DIR` conforme o seu ambiente.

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
WorkingDirectory=/home/seu_usuario/Projects/ps4-games-downloader
ExecStart=/home/seu_usuario/Projects/ps4-games-downloader/.venv/bin/python /home/seu_usuario/Projects/ps4-games-downloader/main.py --bot
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

Ajuste `WorkingDirectory` e `ExecStart` para o seu próprio diretório. Depois ative com:

```bash
systemctl --user daemon-reload
systemctl --user enable --now ps4-downloader.service
```

---

## ⚠️ Modo de operação (Kitsune vs sem navegador)

Por padrão (`USE_KITSUNE=true`), o bot usa o **Kitsune MCP** (navegador Zen/Firefox aberto com a extensão Kitsune) para resolver links do Akirabox e do catálogo. Se o Kitsune não estiver disponível (ex.: navegador não aberto ou extensão desconectada), o bot faz **fallback automático** para o método sem navegador:

* **Busca no catálogo e páginas de jogo**: requisição HTTP direta via `httpx`.
* **Akirabox (Turnstile)**: HTTP direto; se o link `/download/` só aparecer após o Turnstile, abre o **Chrome via patchright** para passar a verificação e ler o link.
* **1fichier**: engine do `1fichier-dl-cli` (sem navegador).

Para forçar o método sem navegador, defina `USE_KITSUNE=false` no `.env`. Nesse caso é necessário ter o Google Chrome instalado (`patchright install chrome`) e, no Linux, o `Xvfb` para o Chrome rodar escondido.

Links do servidor **1fichier** podem ser baixados sem navegador, usando o engine do [1fichier-dl-cli](https://github.com/Mathesu-veLi/1fichier-dl.git) — ative com `FICHIER_DL_USE_ENGINE=true` no `.env` e clone o repositório em `~/Projects/1fichier-dl-cli`.

---

## 🧭 Primeiro uso (checklist rápido)

1. Clone o repositório e entre na pasta:
   ```bash
   git clone https://github.com/seu-usuario/ps4-games-downloader.git
   cd ps4-games-downloader
   ```
2. Crie o ambiente Python e instale as dependências:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
3. Instale as dependências de sistema (`aria2c`, `curl`, `unrar`, `7z`).
4. Configure o arquivo de ambiente:
   ```bash
   cp .env.example .env
   nano .env
   ```
   Preencha `TELEGRAM_BOT_TOKEN`, `LLM_API_KEY`, `PS4_IP`, `PC_IP`, `DIRECT_PACKAGE_INSTALLER_PATH` e revise `DOWNLOAD_DIR`.
5. Abra o navegador (Zen/Floorp) com a extensão **Kitsune** instalada e funcionando.
6. Teste no modo CLI antes de subir o bot:
   ```bash
   .venv/bin/python main.py "Bloodborne"
   ```
7. Se tudo funcionar, inicie o bot do Telegram:
   ```bash
   .venv/bin/python main.py --bot
   ```

Cada solicitação gera um log detalhado em `logs/`, útil para depurar qualquer falha.
