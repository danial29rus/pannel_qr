# Панель для Lumi на `panel.lumibot.ru`

Краткий runbook отдельной установки QR-панели для Lumi. У панели будет собственная база и собственный email pool; она не подключается к базе Витрины и не смешивает её пользователей с Lumi.

## Перед началом

- DNS `A` для `panel.lumibot.ru` должен указывать на IP сервера панели. Если настроен `AAAA`, он тоже должен вести на этот сервер.
- В firewall откройте входящие TCP `22`, `80`, `443`. Порты PostgreSQL, API и frontend наружу не открывайте.
- Ниже предполагается отдельный Ubuntu VPS для панели. Это самый простой способ не смешивать Nginx/Caddy и базы Lumi/Витрины. Для небольшой нагрузки достаточно ориентировочно 2 vCPU, 4 GB RAM и 30 GB SSD.
- Если это отдельный VPS с Nginx, используйте `standalone-nginx`. Если там уже Caddy владеет портами 80/443, не запускайте второй reverse proxy: добавьте `panel.lumibot.ru` в существующий Caddy и подключите API/frontend панели к его Docker network.

На чистом Ubuntu VPS установите системные компоненты и Docker:

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git nginx certbot python3-certbot-nginx gettext-base openssl python3
curl -fsSL https://get.docker.com | sudo sh
sudo systemctl enable --now docker nginx
docker compose version
```

В firewall VPS также разрешите TCP `22`, `80` и `443`, если эти правила ещё не настроены.

## 1. Установить код на VPS

Для отдельного VPS установите Docker, Nginx, Certbot, `envsubst`, `openssl`, `python3`, `curl` и `git`. Затем клонируйте private/public репозиторий панели:

```bash
sudo mkdir -p /opt/panel-lumi
sudo chown "$USER":"$USER" /opt/panel-lumi
git clone <SSH-URL-РЕПОЗИТОРИЯ-PANEL_QR> /opt/panel-lumi
cd /opt/panel-lumi
```

Если каталог уже является Git checkout, используйте `git pull --ff-only`, не клонируйте поверх. Проверьте, что в checkout есть JSON API adapter, partner QR API, миграция `0011_external_payment_request` и последний fix callback queue.

## 2. Задать отдельный `.env.production`

```bash
cd /opt/panel-lumi
cp .env.production.example .env.production
chmod 600 .env.production
sh scripts/generate-secrets.sh
nano .env.production
```

Перенесите выведенные случайные значения в `.env.production`. Установщик ещё раз спросит пароль администратора и перезапишет hash; введите тот же пароль. Затем задайте параметры отдельного Lumi-инстанса:

```env
COMPOSE_PROJECT_NAME=panel-lumi
DEPLOY_MODE=standalone-nginx
PANEL_DOMAIN=panel.lumibot.ru
API_DOMAIN=
POSTGRES_DB=panel_lumi
POSTGRES_USER=panel_lumi
API_BIND_PORT=18180
PANEL_BIND_PORT=15174
COMPOSE_PROFILES=processing
ADMIN_TOKEN=<сгенерированный>
OPERATOR_TOKEN=<сгенерированный>
VIEWER_TOKEN=<сгенерированный>
PANEL_SESSION_SECRET=<сгенерированный>
POSTGRES_PASSWORD=<сгенерированный>
PANEL_ADMIN_USERNAME=admin
ACME_EMAIL=<реальный email для TLS>
BACKUP_DIR=/var/backups/panel-lumi
```

`POSTGRES_PASSWORD`, API tokens и session secret должны быть уникальными. `API_DOMAIN` оставьте пустым, если API должен идти через тот же домен. Порты `18180` и `15174` оставьте стандартными, если они свободны. `ACME_EMAIL` замените на реальный рабочий email. Не коммитьте и не отправляйте `.env.production` партнёру.

Если Nginx уже обслуживает `lumibot.ru` на этом сервере, сначала убедитесь, что для `panel.lumibot.ru` нет существующего Nginx vhost. Установщик откажется перезаписывать такой vhost.

## 3. Установить и проверить панель

```bash
cd /opt/panel-lumi
sudo bash scripts/install-production.sh
```

Установщик применит миграции, создаст отдельный PostgreSQL volume, запустит API/frontend/worker, добавит Nginx vhost и получит TLS сертификат. Проверьте:

```bash
docker compose --env-file .env.production -f docker-compose.prod.yml ps
docker compose --env-file .env.production -f docker-compose.prod.yml logs --tail=100 api worker
curl -fsS https://panel.lumibot.ru/ready
```

Войдите на `https://panel.lumibot.ru`, создайте проект **Lumi** с `external_key=lumi`, включите его и установите комиссию/лимиты. Профиль `processing` должен оставаться включённым: worker панели проверяет статусы и отправляет callbacks.

## 4. Подготовить Lumi email pool

В панели откройте **«Пользователи» → «Импорт email»** и загрузите адреса, которые являются уже зарегистрированными активными аккаунтами Lumi. Lumi API не создаёт новые аккаунты; несуществующий или заблокированный email даст `404`.

Pool пользователей общий внутри одной установки панели. Поэтому на отдельной установке `/opt/panel-lumi` импортируйте только Lumi email. Не копируйте сюда Vitrina email pool.

## 5. Создать подключение Lumi

Получите от Lumi отдельный API token. В панели откройте проект **Lumi** → **«Провайдеры и подключения» → «Универсальное JSON API»** и задайте:

- Base URL: `https://lumibot.ru`
- Create path: `/api/v1/external/payments`
- Status path: `/api/v1/external/payments/{transaction_id}`
- Auth header: `Authorization`
- Auth scheme: `Bearer`
- Auth token: токен, выданный Lumi
- Валюта: `RUB`
- Формат суммы: целые рубли (`integer_major`)
- Request template:

  ```json
  {
    "transaction_id": "{{transaction_id}}",
    "email": "{{email}}",
    "amount_rub": "{{amount_rub}}"
  }
  ```

- Response paths: `id=transaction_id`, `request_id=transaction_id`, `status=status`, `amount=amount_rub`, `payment_url=payment_url`, `qr_url=qr_url`; не задавайте currency path, если его нет в ответе Lumi.
- Status map: `pending → pending`, `succeeded → succeeded`, `failed → failed`, `canceled → cancelled`.
- Provider Secret key: пусто, если Lumi не выдал отдельный signing secret.
- Если требуется прямая NSPK-ссылка, включите **«Получать прямой NSPK URL из hosted checkout через `/sbp`»**. Включайте только если Lumi/MulenPay checkout действительно поддерживает этот endpoint.

Создайте подключение и убедитесь, что оно добавлено активным маршрутом проекта Lumi. Задайте лимиты, включая минимальную сумму `100 ₽`, максимальную `500 000 ₽`, дневные лимиты и cooldown.

### Ограничение Lumi `202 preparing`

В документации Lumi создание может вернуть `202`, `stage=preparing`, `payment_url=null` и `retry_after`. **Текущий generic adapter панели рассчитан на получение ссылки в ответе create и полностью этот асинхронный сценарий не поддерживает.** При `202 preparing` он может повторить create, а затем записать локальную операцию как `failed` и включить cooldown.

До production-трафика нужен кодовый этап: сохранить preparing операцию, вернуть партнёру `202 + retry_after`, опрашивать Lumi status, а при появлении `payment_url` сохранить ссылку и отдать её через partner status endpoint. Также надо вернуть `stage` и `retry_after` в partner API. Пока этот этап не реализован и не проверен, Lumi подключение можно проверять только на ответах Lumi `200/stage=awaiting` с готовым URL; неизвестно, когда Lumi вернёт `202`.

## 6. Подключить партнёра

Сгенерируйте в проекте Lumi отдельные **Auth token** и **Secret key** в блоке **«Реквизиты интеграции партнёра»**. Укажите HTTPS webhook URL, выданный партнёром. Это URL, куда панель отправит итоговый статус; не подставляйте вместо него `https://lumibot.ru` или URL панели.

Для собственного signed partner API используйте:

```text
POST https://panel.lumibot.ru/api/v1/external/lumi/payments
GET  https://panel.lumibot.ru/api/v1/external/lumi/payments/{transaction_id}
```

Body create: `transaction_id` UUID и `amount_rub` целым числом. Панель сама выберет email. Auth token передаётся как `X-Platform-Token`; Secret key используется в HMAC `X-Platform-Signature`.

Если PWallet Standard может вызывать **только** `/api/v1/transactions/qr`, это другой legacy контракт. В поле API URL укажите только `https://panel.lumibot.ru`, если PWallet сам дописывает `/api/v1/transactions/qr`. Этот endpoint ждёт `amount`, `currency`, `merchant_transaction_id` и `webhook_url`; email выберет панель. Bearer token используется, `X-Signature` этим legacy endpoint не проверяется. В текущей панели нет `GET /api/v2/balance`; если PWallet Standard требует этот запрос, потребуется его отключить или отдельно реализовать balance endpoint по спецификации PWallet.

## 7. Проверить на тестовой операции

1. Убедитесь, что create/status Lumi provider route привязан к проекту Lumi, активен и имеет нужные лимиты.
2. Отправьте новую test операцию на минимальную согласованную сумму, UUID создайте один раз.
3. Проверьте ответ панели. Если пришёл direct QR, `payment_url`/`qr_url` начинаются с `https://qr.nspk.ru/`; если Lumi вернул `202 preparing`, учтите ограничение выше.
4. После оплаты дождитесь status poll от панели. Партнёр считается успешным только при callback `status=paid`, `paid=true` с корректной подписью.
5. Повторяйте сетевой create только с тем же UUID и той же суммой. Новый UUID создаёт новую покупку и может выбрать тот же email.

Для обновления после публикации изменений:

```bash
cd /opt/panel-lumi
git pull --ff-only
docker compose --env-file .env.production -f docker-compose.prod.yml run --rm migrate
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build api frontend worker
```

Не выполняйте `docker compose down -v`: volume содержит базу и imported email pool.
