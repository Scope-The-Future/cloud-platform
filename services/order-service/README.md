
## Stripe Checkout для тестирования

`POST /api/v1/orders/{id}/stripe-checkout` требует access JWT владельца заказа и создаёт одну Checkout Session на заказ. Сумма и валюта берутся только из БД. Настройки: `STRIPE_SECRET_KEY` (только `sk_test_...`), `STRIPE_WEBHOOK_SECRET` (`whsec_...`), `STRIPE_SUCCESS_URL`, `STRIPE_CANCEL_URL`. Примените миграцию Alembic `0004_stripe_checkout`. Ключи задаются окружением и в Git не добавляются.

Stripe отправляет подписанный webhook `checkout.session.completed` на `POST /api/v1/stripe/webhook`. Обрабатываются только тестовые события с `payment_status=paid`, совпадающими session id, суммой и валютой; запись оплаты, истории и outbox атомарна. Повторная доставка не отправляет заказ повторно. Редирект клиента сам по себе оплату не подтверждает. Stripe CLI можно настроить на пересылку событий в этот endpoint.

Это тестовая интеграция. Настоящие карты и live-ключи не поддерживаются. Для возвратов и опоздавших оплат пока нет автоматической отправки refund в Stripe: заказ помечается `refund_pending` и требует ручной обработки. До production необходимы надёжные возвраты, согласование срока жизни Checkout и заказа, мониторинг и проверка на реальном тестовом аккаунте Stripe.
