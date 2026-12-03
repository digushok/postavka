// Нужен только для того, чтобы браузер предложил «Установить приложение» (ярлык на рабочий стол).
// Ничего не кэширует: все запросы идут на сервер как обычно, обновления видны сразу.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
