# Migração de systemd para Docker Compose

O bot usa polling; não execute a unit e o contêiner ao mesmo tempo com o mesmo token. A unit `uem-bot.service` permanece no repositório apenas como referência para rollback.

Na raiz do projeto, com o usuário dono de `.env`, `data/` e `logs/`, prepare a imagem enquanto o serviço antigo continua em execução:

```bash
export BOT_UID="$(id -u)" BOT_GID="$(id -g)"
docker compose config --quiet
docker compose build
```

Preserve o `.env` original, incluindo `ENCRYPTION_KEY`, e faça um backup protegido do SQLite antes da troca. Para copiar os arquivos do SQLite diretamente, pare o serviço antes e inclua eventuais arquivos auxiliares (`-wal`, `-shm`). O Compose reutiliza os diretórios atuais, sem mover o banco ou os logs.

```bash
sudo systemctl disable --now uem-bot.service
systemctl is-active uem-bot.service   # deve retornar inactive
```

Só prossiga se a unit estiver desativada e parada:

```bash
docker compose up -d --no-build
docker compose ps
docker compose logs --tail=50 bot
```

Confirme `Bot is running` e teste `/start` no Telegram. O Docker precisa estar habilitado no boot para que a política `unless-stopped` restaure automaticamente o contêiner após a reinicialização do host.

## Rollback

Pare o contêiner antes de reativar a unit instalada:

```bash
docker compose down && sudo systemctl enable --now uem-bot.service
```

O `.env`, o banco e os logs permanecem no host.
