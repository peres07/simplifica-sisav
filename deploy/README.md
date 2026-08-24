# Deploy com systemd

A unit `uem-bot.service` mantém o bot em execução com o ambiente virtual do
projeto, aguarda a rede ficar disponível e aplica proteções compatíveis com o
banco e os logs locais.

## Aplicação

Antes de instalar, confirme que o ambiente virtual está atualizado:

```bash
cd /home/deploy/simplificasisav
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -v
```

Instale a unit e proteja os arquivos que já existem:

```bash
sudo cp deploy/uem-bot.service /etc/systemd/system/uem-bot.service
sudo chmod 600 .env data/bot.db logs/bot.log
sudo chmod 700 data logs
sudo systemd-analyze verify /etc/systemd/system/uem-bot.service
sudo systemctl daemon-reload
sudo systemctl restart uem-bot.service
```

## Validação

```bash
systemctl status uem-bot.service --no-pager
journalctl -u uem-bot.service -n 100 --no-pager
pgrep -af '/home/deploy/simplificasisav/main.py'
```

O status deve ser `active (running)`, os logs devem conter `Bot is running` e
deve existir exatamente um processo do bot.

## Rollback

Antes da primeira aplicação, guarde uma cópia da unit atual:

```bash
sudo cp /etc/systemd/system/uem-bot.service \
  /etc/systemd/system/uem-bot.service.bak
```

Para reverter:

```bash
sudo cp /etc/systemd/system/uem-bot.service.bak \
  /etc/systemd/system/uem-bot.service
sudo systemctl daemon-reload
sudo systemctl restart uem-bot.service
```
