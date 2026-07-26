# Polymarket Paper Rebalancer v1

Исследовательский бот для BTC/ETH 5-minute Up/Down markets. Эта версия **не умеет отправлять реальные ордера**: она только получает рынки и стаканы, читает Binance, моделирует покупки и записывает объяснение каждого решения.

## Render

1. Создайте новый Background Worker из этого репозитория.
2. Build command: `pip install -r requirements.txt`
3. Start command: `python bot.py`
4. Подключите Persistent Disk к `/var/data` (1–5 GB достаточно для v1).
5. Environment variables:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
   - `DATA_DIR=/var/data`

Желательные начальные параметры для депозита около $100:

- `BTC_PAPER_LOT=2`
- `ETH_PAPER_LOT=2`
- `MAX_MARKET_CAPITAL_USDC=20`
- `MAX_WORST_PNL_LOSS=4`
- `MIN_SCORE=0.08`

## Telegram

- `/status`
- `/ping`
- `/help`

## Что проверяем

Алгоритм оценивает, насколько очередная покупка улучшает худший PnL, уменьшает перекос между результатами UP/DOWN, учитывает цену, спред и небольшой контртрендовый фильтр Binance. Все коэффициенты пока являются исследовательской гипотезой, а не доказанной копией чужой стратегии.
