# Simplifica SISAV

Bot de Telegram para consultar notas e faltas do SAV da Universidade Estadual de Maringá (UEM) e receber avisos quando as notas mudarem.

> Versão atual: `v0.2.0`.

## Usar o bot

1. Abra a conversa privada com [@SimplificaSisavBot](https://t.me/SimplificaSisavBot) no Telegram.
2. Envie `/cadastrar` e informe o RA e a senha do SAV.
3. Consulte os dados com os comandos abaixo.

Exemplos da `v0.2.0`:

```text
/notas
/notas 2025
/medias
/medias 2025
/gradecurricular 40
```

- `/notas [ano]`: mostra as notas; sem ano, usa o ano atual.
- `/medias [ano]`: lista as médias finais e quantas matérias ficaram em cada faixa. Sem ano, considera todo o histórico. O filtro muda a lista e a tabela; o IRA e a estimativa de láurea continuam usando todos os anos.
- `/gradecurricular TOTAL`: informa o total de disciplinas da matriz completa para a estimativa de láurea quando o SISAV não confirma esse total.

O relatório de médias usa as faixas **abaixo de 6,0**, **6,0–6,9**, **7,0–7,9**, **8,0–8,9**, **9,0–9,9** e **10,0**. O IRA usa as notas finais de todos os anos: soma de `nota final × carga horária` dividida pela soma das cargas horárias dessas matérias. A fonte é o [Histórico Escolar do Aluno no SAV](https://des.uem.br/documentos/manualsav_alunos.pdf#page=5). Se faltar a carga horária de alguma disciplina com nota final, o bot informa que o cálculo está indisponível.

Em caso de repetição, cada tentativa com nota final cursada na UEM entra no IRA; a tabela usa uma nota por disciplina, a mais recente no período consultado. Aproveitamentos e dispensas sem confirmação de que foram cursados na UEM ficam fora do IRA e da tabela.

Se o mesmo RA tiver vários cursos e o SISAV não indicar o curso atual, o bot não combina os históricos.

A estimativa de láurea segue o [art. 90 do Regimento Geral da UEM](https://daa.uem.br/estudante/graduacao/manuais-e-tutoriais/regimento-geral#page=13): pelo menos dois terços dos componentes da matriz completa precisam ter nota final `9,0` ou maior obtida na UEM. A meta é arredondada para cima: uma matriz de 40 componentes exige 27 com essa nota e admite até 13 abaixo de `9,0`.

Informe o total de componentes da sua matriz, incluindo os que faltam cursar. Consulte a matriz no [catálogo de currículos vigentes da UEM](https://daa.uem.br/horarios-2026/curriculo-vigente). O resultado do bot é uma estimativa; confirme a concessão e os critérios oficiais com a UEM.

### Outros comandos

| Comando | Ação |
|---|---|
| `/start` | Exibe as instruções iniciais |
| `/cadastrar` | Cadastra ou atualiza RA e senha |
| `/faltas` | Consulta faltas e frequência |
| `/status` | Mostra cadastro e monitoramento |
| `/remover` | Remove os dados armazenados pelo bot |
| `/ajuda` | Lista os comandos |
| `/cancelar` | Cancela um cadastro em andamento |

## Funcionalidades

- Consulta o portal SAV e monitora alterações de notas.
- Envia notificações de notas novas, alteradas ou removidas.
- Pode anunciar uma versão aos usuários cadastrados pelo Telegram, após autorização do operador.
- Usa SQLite por padrão ou PostgreSQL opcional.
- Aceita proxies HTTP, HTTPS e SOCKS5.
- Criptografa a senha armazenada quando `ENCRYPTION_KEY` está configurada.

## Executar com Docker Compose

Requisitos: Docker com Compose, um token criado no [@BotFather](https://t.me/BotFather) e uma chave Fernet. O comando abaixo gera a chave usando apenas a biblioteca padrão do Python 3.

```bash
umask 077
cp -n .env.example .env
mkdir -p data logs
python3 -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'
```

Preencha `TELEGRAM_BOT_TOKEN` e `ENCRYPTION_KEY` no `.env`. Em instalações existentes, preserve a chave atual: trocá-la impede a leitura das senhas já salvas.

```bash
export BOT_UID="$(id -u)" BOT_GID="$(id -g)"
docker compose up -d --build
docker compose ps
docker compose logs --tail=50 bot
```

O bot usa polling e não publica portas. O SQLite e os logs ficam em `data/` e `logs/`. Não execute duas instâncias com o mesmo token; para substituir uma instalação `systemd`, siga o [guia de migração](deploy/README.md).

## Executar localmente

Requisito: Python 3.10 ou superior.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Preencha o token e a chave no `.env`, como na configuração com Docker, e execute `python main.py`. No Windows, ative o ambiente com `.venv\Scripts\activate`.

## Configuração

As variáveis são lidas do `.env`:

| Variável | Padrão | Uso |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | obrigatório | Token do bot |
| `DATABASE_URL` | `sqlite+aiosqlite:///data/bot.db` | Banco SQLite ou PostgreSQL |
| `ENCRYPTION_KEY` | vazio | Chave Fernet das senhas |
| `USE_PROXY` | `False` | Ativa proxies |
| `PROXY_LIST` | vazio | URLs de proxy separadas por vírgula |
| `REQUEST_TIMEOUT` | `30` | Timeout HTTP em segundos |
| `MAX_RETRIES` | `3` | Tentativas por requisição |
| `DEFAULT_CHECK_INTERVAL` | `300` | Intervalo de monitoramento em segundos |
| `MAX_CONSECUTIVE_FAILURES` | `5` | Falhas de login antes de pausar o monitoramento |
| `CHANGELOG_NOTIFY_VERSION` | vazio | Autoriza o anúncio somente se for igual à versão em execução |
| `LOG_LEVEL` | `INFO` | Nível dos logs |

Exemplo de PostgreSQL:

```dotenv
DATABASE_URL=postgresql+asyncpg://user:password@localhost:5432/botdb
```

Instale `asyncpg` e use um endereço acessível ao contêiner; dentro dele, `localhost` aponta para o próprio contêiner.

### Publicar o changelog

Faça primeiro o deploy com `CHANGELOG_NOTIFY_VERSION` vazio. Valide o login no SAV e os relatórios `/notas` e `/medias` no Telegram. Só depois defina `CHANGELOG_NOTIFY_VERSION=v0.2.0` no `.env` de produção e recrie o contêiner (`docker compose up -d --no-build --force-recreate bot`). O envio é registrado por versão e por usuário no banco; reiniciar o processo não reenvia entregas confirmadas. Uma futura versão exige autorização própria.

## Privacidade e segurança

- RA, senha e resultados acadêmicos são tratados para autenticar no SAV, responder às consultas e monitorar alterações.
- A senha é persistida com Fernet somente quando `ENCRYPTION_KEY` está definida. Não opere o bot sem essa chave.
- Mensagens passam pelo Telegram, e as consultas enviam as credenciais ao portal SAV. Quem opera a instância controla banco, logs e backups.
- `/remover` exclui o cadastro e os dados acadêmicos mantidos pelo bot, mas não apaga mensagens do Telegram nem backups externos do operador.
- Proteja `.env`, `data/` e `logs/`; não os versione. Faça backups protegidos e limite o acesso ao host.
- O projeto não é um serviço oficial da UEM e depende da estrutura e da disponibilidade do SAV.

## Desenvolvimento

```bash
TELEGRAM_BOT_TOKEN=test python -m unittest discover
```

Componentes principais: `bot/` registra comandos, `scraper/` acessa o SAV, `services/` calcula e compara resultados, `scheduler/` agenda verificações e `database/` persiste os dados.

## Licença

Distribuído sob a [Licença MIT](LICENSE).
