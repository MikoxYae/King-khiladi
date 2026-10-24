# Manual payment mode

Settings > Payment > Payment Mode. Disable payments before changing mode, then enable again. Manual mode needs UPI ID but not gateway API key. Existing automatic orders retain their payment_mode; avoid switching while automatic payments are pending. Owner receives screenshot and alone can approve or reject. The approval reuses existing membership and channel delivery services. Order and settings collections are preserved; optional fields are added without migrations.

Owner must start the bot privately first, otherwise Telegram cannot deliver receipts. Check actual bank/UPI credit independently; screenshots can be forged. Review turnaround is not guaranteed. Screenshot receipt submission is one active order per user at a time; for multiple simultaneous manual orders, submit the most recently requested one first. Automatic provider polling is paused while manual mode is selected.

No live payment gateway or Telegram test was performed. Always test with a small amount before accepting customer payments.
