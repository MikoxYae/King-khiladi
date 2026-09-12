# VC Gateway payment migration

The selling flow now uses VC Gateway Pro for automatic UPI payment verification.

- Endpoint: `https://vcgatewaypro.com/payment_api.php`
- Method: GET
- Parameters: `api_key`, `order_id`, `amount`
- Compatibility fallback: `orer_id` is retried only when the provider explicitly rejects/not-founds `order_id`.
- Statuses handled: SUCCESS, PENDING, FAILED, INVALID, NOT_FOUND plus compatible normalized variants.
- UPI ID and API key are configured at runtime from `/settings` and stored in MongoDB.
- QR codes are generated locally; no third-party QR image API is required.
- Order IDs use `ORD + YYMMDD + six random uppercase alphanumeric characters` by default.
