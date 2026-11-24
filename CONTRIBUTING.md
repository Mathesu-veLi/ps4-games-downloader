# Contribuindo com o PS4 Games Downloader

Obrigado pelo interesse em contribuir! Este projeto automatiza todo o caminho de um jogo de PS4: **busca no catálogo → escolha da versão por LLM → resolução de links → download → extração → instalação remota no PS4**. Qualquer ajuda é bem-vinda, seja corrigindo bugs, melhorando a documentação, adicionando novos provedores de LLM ou suporte a mais hosts de download.

## Como contribuir

1. **Abra uma issue** antes de enviar um PR, especialmente para mudanças grandes. Discuta o que você pretende fazer para evitar trabalho duplicado.
2. **Fork o repositório** e crie uma branch a partir de `master`:

   ```bash
   git checkout -b sua-mejoria
   ```

3. **Faça suas mudanças** e rode os testes e o linter:

   ```bash
   python3 -m unittest discover -s tests
   pip install -e ".[dev]"
   ruff check .
   ```

4. **Commit mensagens claras** no estilo conventional commits:

   ```bash
   git commit -m "feat(resolver): suporte a novo host de downloads"
   ```

5. **Abra um Pull Request** descrevendo o que mudou, por que e como testar.

## Áreas que precisam de ajuda

- **Novos provedores de LLM** em `llm_parser.py` (atualmente: gemini, kilo, groq, openrouter, ollama, deepseek).
- **Novos hosts/resolvedores de links** em `resolver.py` (Akirabox, 1fichier, encurtadores).
- **Mais testes** — a suíte usa doubles para rede, navegador, Kitsune, Telegram e 1fichier-dl.
- **Melhorias na documentação** (`README.md`, `CONTRIBUTING.md`, comentários no código).
- **Traduções** da interface do bot e da documentação.

## Regras gerais

- Não commite segredos: `.env` nunca é versionado (use `.env.example` como modelo).
- Não versione arquivos grandes (`.pkg`, `.rar`, `.zip`, `.7z`) nem logs/PIDs.
- Mantenha mensagens de commit e documentação em português do projeto.
- Respeite a licença do projeto (veja `LICENSE`).

## Código de conduta

Seja respeitoso e construtivo em issues, PRs e discussões. O objetivo é construir uma ferramenta útil e aberta para a comunidade.

## Licença

Ao contribuir, você concorda que suas mudanças sejam distribuídas sob a mesma licença do projeto (veja `LICENSE`).
