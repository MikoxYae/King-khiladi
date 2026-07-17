# Sellgram live profile update

Applied profile:
- UPI: `paytm.s20gmbu@pty`
- Merchant: `6ZTV7M`
- Status route: `https://ptapi.sellgram.in/status/{orderid}?api_key={apikey}&merchant=6ZTV7M`

The status client uses the documented GET request first and automatically retries with POST on method/validation responses (400/405/415/422). The POST fallback sends `api_key` and `merchant` in both query parameters and form data for gateway compatibility.

At startup only the UPI ID and merchant profile are synchronized. Existing API key, payee name, payment enabled state, products, plans, orders and users are preserved.
