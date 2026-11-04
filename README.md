# 🎮 PS4 Games Downloader & Installer Bot

Automação completa para solicitar jogos de PS4 via Telegram (ou CLI), buscar no seu catálogo de jogos, selecionar a melhor versão (priorizando idioma PT-BR e servidor Akirabox), resolver links de download pelo Zen Browser (via Kitsune), baixar para o HDD com `aria2c`, extrair arquivos compactados e instalar remotamente no PS4 com o `DirectPackageInstaller`.

---

## 🛠️ Como Funciona o Fluxo

1. **Pedido**: Você envia o nome do jogo no Telegram (ex: `Bloodborne`).
2. **Busca no Catálogo**: O bot pesquisa no seu site / dlpsgame e obtém os dados do jogo.
3. **Análise com LLM (Totalmente Desacoplada)**: A IA analisa as opções e seleciona automaticamente a versão ideal:
   * 1º Prioridade: Voz/Dublagem em Português.
   * 2º Prioridade: Legendas em Português (USA > EUR).
   * Servidor: Preferência absoluta para **Akirabox**.
   * Identifica links de Jogo Base, Update oficial e DLCs, além da senha dos arquivos.
4. **Resolução de Link com Kitsune**: O bot abre uma aba em segundo plano no seu **Zen Browser** (via Kitsune MCP), onde os scripts do Akirabox geram a URL direta do CDN.
5. **Download em Alta Velocidade**: O `aria2c` baixa os pacotes diretamente para o `/mnt/HDD/Downloads/PS4` (economizando o espaço do sistema).
6. **Descompactação Inteligente**: Se vier em `.rar` (inclusive multi-partes) ou `.zip`, o bot extrai com a senha correta e remove os arquivos compactados para liberar disco.
7. **Instalação no PS4**: O bot checa se o console está ligado e dispara a instalação sequencialmente (Base ➔ Update ➔ DLCs) através do `DirectPackageInstaller.Desktop`. Se o PS4 estiver desligado, ele notifica no Telegram e aguarda você ligá-lo com um botão interativo!

---

## 📝 Logs de Execução

Cada solicitação (via Telegram ou CLI) gera um arquivo de log próprio em `logs/`:

```
logs/Bloodborne-21-11-2026-19-37-12.log
```

O log reúne, em ordem cronológica:

* Contexto do ambiente (console, firmware, LLM, rede, espaço livre no HDD);
* Busca no catálogo e páginas candidatas carregadas;
* Prompt completo enviado à LLM e resposta bruta recebida;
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

Enquanto um `GameLogger` está ativo, todas as mensagens do módulo `logging` da
aplicação são encaminhadas automaticamente para o log da solicitação, inclusive
quando várias requisições rodam em paralelo no bot.

---

## 🤖 Provedores de LLM Suportados (Totalmente Configurável)

Você pode trocar de provedor apenas alterando as variáveis no `.env`:

| Provedor | Custo / Plano | Configuração no `.env` |
| :--- | :--- | :--- |
| **Google Gemini** (Padrão) | Gratuito no AI Studio | `LLM_PROVIDER=gemini`<br>`LLM_API_KEY=sua_chave`<br>`LLM_MODEL=gemini-2.5-flash` |
| **Groq Cloud** | Gratuito e Ultra Rápido | `LLM_PROVIDER=groq`<br>`LLM_API_KEY=sua_chave`<br>`LLM_MODEL=llama-3.3-70b-versatile` |
| **OpenRouter** | Gratuito (modelos `:free`) | `LLM_PROVIDER=openrouter`<br>`LLM_API_KEY=sua_chave`<br>`LLM_MODEL=meta-llama/llama-3.3-70b-instruct:free` |
| **Ollama** | 100% Local / Offline | `LLM_PROVIDER=ollama`<br>`LLM_MODEL=qwen2.5:latest` |
| **DeepSeek** | Pago / Baixíssimo Custo | `LLM_PROVIDER=deepseek`<br>`LLM_API_KEY=sua_chave`<br>`LLM_MODEL=deepseek-chat` |
| **Custom / vLLM** | Personalizado | `LLM_PROVIDER=custom`<br>`LLM_BASE_URL=http://localhost:8000/v1` |

---

## 🚀 Instalação e Uso

### 1. Pré-requisitos
* `aria2c`, `unrar`, `7z` (instalados no sistema)
* `Zen Browser` em execução com a extensão Kitsune
* `DirectPackageInstaller.Desktop` em `~/Documentos/DirectPackageInstaller/`

### 2. Configurar o `.env`
Edite o arquivo `/home/veli/Projects/ps4-games-downloader/.env`:
```bash
cp .env.example .env
nano .env
```

### 3. Como Executar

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
