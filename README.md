# Bot de Notas UEM (SAV)

Bot de Telegram que consulta e monitora notas e faltas de estudantes da Universidade Estadual de Maringá (UEM) no portal SAV (`npd.uem.br/sav`), enviando notificações automáticas quando há alterações.

## Funcionalidades

- Cadastro via conversa no Telegram (RA e senha), com validação das credenciais no próprio portal
- Consulta imediata de notas por disciplina/avaliação e de faltas/frequência
- Monitoramento automático periódico com notificação de alterações (notas novas, alteradas ou removidas)
- Desativação automática do monitoramento após falhas consecutivas de login, com aviso ao usuário
- Senhas armazenadas com criptografia Fernet
- Suporte opcional a proxies HTTP/HTTPS/SOCKS5 com rotação e bloqueio temporário de proxies com falha
- SQLite por padrão (zero configuração) ou PostgreSQL opcional
- Remoção completa dos dados do usuário a qualquer momento

## Como funciona

O bot é escrito em Python assíncrono e organizado em camadas:

1. `bot/handlers.py` registra os comandos do Telegram e a conversa de cadastro.
2. `scraper/` faz login no portal SAV e interpreta o HTML das páginas (BeautifulSoup).
3. `services/` compara o snapshot de notas salvo no banco com o atual e envia as notificações.
4. `scheduler/monitor.py` agenda, por usuário, verificações periódicas via JobQueue do python-telegram-bot.
5. `database/` persiste usuários e notas com SQLAlchemy async.
6. `utils/` cuida da criptografia (Fernet) e do gerenciamento de proxies.

O `main.py` monta e inicia tudo: cria os diretórios `data/` e `logs/`, configura o logging e sobe o bot em modo polling.

## Pré-requisitos

- Python 3.10 ou superior
- Um bot criado no [@BotFather](https://t.me/BotFather) (guarde o token)

## Deploy com Docker Compose

Com Docker e o plugin Docker Compose instalados, execute na raiz do projeto como o usuário que será dono dos arquivos do bot:

```bash
umask 077
cp -n .env.example .env
mkdir -p data logs
export BOT_UID="$(id -u)" BOT_GID="$(id -g)"
```

Preencha `TELEGRAM_BOT_TOKEN` e `ENCRYPTION_KEY` no `.env` antes de iniciar uma instalação nova. Em uma instalação existente, preserve o `.env` e a chave Fernet atual.

```bash
docker compose up -d --build
docker compose ps
docker compose logs --tail=50 bot
```

O contêiner roda sem publicar portas: o Telegram é consultado por polling. O `.env` é montado somente para leitura; o SQLite e o arquivo de log permanecem no host, em `data/` e `logs/`. Defina `BOT_UID` e `BOT_GID` novamente se abrir outro terminal e precisar recriar o contêiner.

Se o bot já estiver rodando via `systemd`, siga o [guia de migração](deploy/README.md) antes de iniciar o contêiner com o mesmo token.

## Instalação local

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

Edite o `.env` e preencha pelo menos o `TELEGRAM_BOT_TOKEN`.

### Chave de criptografia (`ENCRYPTION_KEY`)

A chave criptografa as senhas dos usuários antes de salvá-las no banco. Gere uma com:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Cole o valor gerado em `ENCRYPTION_KEY` no `.env`. Sem essa chave, as senhas são armazenadas de forma insegura (o bot registra um aviso no log ao iniciar).

## Configuração

Todas as variáveis são lidas do `.env`:

| Variável | Padrão | Descrição |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — (obrigatória) | Token do bot criado no @BotFather |
| `DATABASE_URL` | `sqlite+aiosqlite:///data/bot.db` | URL do banco (SQLite ou PostgreSQL) |
| `ENCRYPTION_KEY` | vazio | Chave Fernet para criptografar senhas |
| `USE_PROXY` | `False` | Ativa o uso de proxies |
| `PROXY_LIST` | vazio | Proxies separados por vírgula (`http://`, `https://`, `socks5://`) |
| `REQUEST_TIMEOUT` | `30` | Timeout das requisições HTTP, em segundos |
| `MAX_RETRIES` | `3` | Tentativas por requisição ao portal |
| `DEFAULT_CHECK_INTERVAL` | `300` | Intervalo padrão entre verificações, em segundos |
| `MAX_CONSECUTIVE_FAILURES` | `5` | Falhas de login consecutivas antes de desativar o monitoramento |
| `LOG_LEVEL` | `INFO` | Nível de log (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |

## Execução

```bash
python main.py
```

O bot cria automaticamente os diretórios `data/` (banco) e `logs/` (arquivo `bot.log`). Pare com `Ctrl+C`.

## Comandos do bot

| Comando | Descrição |
|---|---|
| `/start` | Boas-vindas e instruções rápidas |
| `/cadastrar` | Cadastrar ou atualizar RA e senha (conversa guiada) |
| `/notas` | Consultar todas as notas agora |
| `/faltas` | Consultar faltas e frequência agora |
| `/status` | Status do cadastro e do monitoramento |
| `/remover` | Apagar todos os seus dados e parar o monitoramento |
| `/ajuda` | Lista completa de comandos |
| `/cancelar` | Cancelar o cadastro (disponível apenas durante `/cadastrar`) |

## Banco de dados

- **SQLite (padrão):** não exige configuração; o banco fica em `data/bot.db`.
- **PostgreSQL (opcional):** instale o driver `asyncpg` (descomente a linha em `requirements.txt` e reconstrua a imagem para Docker, ou execute `pip install asyncpg` no ambiente local) e ajuste a `DATABASE_URL`:

  ```
  DATABASE_URL=postgresql+asyncpg://user:password@localhost:5432/botdb
  ```

  No Docker, use um endereço de banco acessível ao contêiner: `localhost` aponta para o próprio contêiner.

## Proxies (opcional)

Defina `USE_PROXY=True` e liste os proxies em `PROXY_LIST`:

```
PROXY_LIST=http://user:pass@proxy1:8080,http://proxy2:8080,socks5://user:pass@proxy3:1080
```

Proxies com falha são temporariamente bloqueados (cooldown) e voltam à rotação automaticamente. Para usar SOCKS5, instale o driver `aiohttp-socks` (`pip install aiohttp-socks`).

## Segurança

- Não versione o `.env` — ele já está no `.gitignore`, junto com `data/` e `logs/`.
- As senhas do portal são criptografadas com Fernet quando `ENCRYPTION_KEY` está configurada.
- Sem `ENCRYPTION_KEY`, as senhas ficam armazenadas de forma insegura (texto puro) e o bot emite um aviso no log.
- `/remover` apaga todos os dados do usuário (credenciais e notas).

## Estrutura do projeto

```
.
├── main.py              # Entrypoint (montagem e inicialização)
├── bot/                 # Handlers dos comandos do Telegram
├── config/              # Settings via pydantic-settings (.env)
├── database/            # Modelos e repositório (SQLAlchemy async)
├── scheduler/           # Monitoramento periódico (JobQueue)
├── scraper/             # Cliente HTTP e parsers do portal SAV
├── services/            # Comparação de notas e notificações
├── utils/               # Criptografia Fernet e proxies
├── data/                # Banco SQLite (criado em runtime)
├── logs/                # Logs (criado em runtime)
├── requirements.txt
└── .env.example
```

## Limitações e observações

- A integração depende do HTML e da disponibilidade do portal SAV; mudanças no portal podem quebrar a leitura dos dados.
- Execute os testes locais com `python -m unittest discover`.

## Licença

Este projeto não possui licença definida.
