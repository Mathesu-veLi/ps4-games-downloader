# 🎮 PS4 Games Downloader & Installer Bot

Automação completa para solicitar jogos de PS4 via Telegram (ou CLI), buscar no seu catálogo de jogos, selecionar a melhor versão (priorizando idioma PT-BR e servidor Akirabox), resolver links de download pelo Zen Browser (via Kitsune), baixar para o HDD com `aria2c`, extrair arquivos compactados e instalar remotamente no PS4 com o `DirectPackageInstaller`.

---

## 🛠️ Como Funciona o Fluxo

1. **Pedido**: Você envia o nome do jogo no Telegram (ex: `Bloodborne`).
2. **Busca no Catálogo**: O bot pesquisa no seu site / dlpsgame e obtém os dados do jogo.
3. **Análise com Gemini LLM**: A IA analisa as opções e seleciona automaticamente a versão ideal:
   * 1º Prioridade: Voz/Dublagem em Português.
   * 2º Prioridade: Legendas em Português (USA > EUR).
   * Servidor: Preferência absoluta para **Akirabox**.
   * Identifica links de Jogo Base, Update oficial e DLCs, além da senha dos arquivos.
4. **Resolução de Link com Kitsune**: O bot abre uma aba em segundo plano no seu **Zen Browser** (via Kitsune MCP), onde os scripts do Akirabox geram a URL direta do CDN.
5. **Download em Alta Velocidade**: O `aria2c` baixa os pacotes diretamente para o `/mnt/HDD/Downloads/PS4` (economizando o espaço do sistema).
6. **Descompactação Inteligente**: Se vier em `.rar` (inclusive multi-partes) ou `.zip`, o bot extrai com a senha correta e remove os arquivos compactados para liberar disco.
7. **Instalação no PS4**: O bot checa se o console está ligado e dispara a instalação sequencialmente (Base ➔ Update ➔ DLCs) através do `DirectPackageInstaller.Desktop`. Se o PS4 estiver desligado, ele notifica no Telegram e aguarda você ligá-lo com um botão interativo!

---

## 🚀 Configuração

### 1. Pré-requisitos do Sistema
Já configurados na sua máquina:
* `aria2c`, `unrar`, `7z`
* `Zen Browser` em execução com a extensão Kitsune e FastForward
* `DirectPackageInstaller.Desktop` em `~/Documentos/DirectPackageInstaller/`

### 2. Configurar o arquivo `.env`
Edite o arquivo `/home/veli/Projects/ps4-games-downloader/.env`:

```env
# Token do seu bot no Telegram (crie com @BotFather)
TELEGRAM_BOT_TOKEN=seu_token_aqui

# Seu ID do Telegram (para proteger o bot; opcional)
TELEGRAM_ALLOWED_USERS=

# Chave gratuita da API do Gemini (https://aistudio.google.com/)
GEMINI_API_KEY=sua_gemini_api_key_aqui
GEMINI_MODEL=gemini-2.5-flash

# Site catálogo (dlpsgame.com ou o domínio do seu próprio site)
SITE_BASE_URL=https://dlpsgame.com
DEFAULT_ARCHIVE_PASSWORD=DLPSGAME.COM

# Diretório de destino no HDD
DOWNLOAD_DIR=/mnt/HDD/Downloads/PS4

# Configurações do PS4 e PC
PS4_IP=192.168.100.8
PC_IP=192.168.100.10
```

---

## 💻 Como Executar

### Modo Bot do Telegram:
```bash
cd /home/veli/Projects/ps4-games-downloader
.venv/bin/python main.py --bot
```

### Modo Terminal / CLI (para testes rápidos):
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
