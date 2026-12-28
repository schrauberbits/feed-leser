# Feed-Leser

Feed-Leser nach dem Prinzip von nooshub: Eine GitHub Action holt etwa alle 5 Minuten alle Feeds aus `feeds.json`,
fasst gleiche Meldungen mit einem kleinen Ähnlichkeitsmodell (ohne Sprachmodell) zu Themen zusammen und legt das
Ergebnis in den Zweig `data`. Die Leseseite (`index.html`, GitHub Pages) zeigt oben das Thema mit den meisten
ungelesenen Beiträgen; ein Thema gilt als gelesen, sobald es beim Scrollen nach oben verschwindet (aufgeklappte Themen
erst, wenn sie fast ganz verschwunden sind). Aufgeklappt zeigt ein Thema jeden Beitrag nur mit Logo der Nachrichtenseite
(aus dem Feed, fehlt es dort, das Symbol der Startseite) und Überschrift; nach links wischen zeigt die ganze Beschreibung. Darüber zeigt
eine Zeitlinie den ganzen Zeitraum mit einem Punkt je Meldung (Tippen springt), links daneben vergrößert eine Leiste den gerade
sichtbaren Ausschnitt. Der Gelesen-Stand kann über ein
privates Gist zwischen Geräten abgeglichen werden.

- Takt: Jeder Abruf startet nach rund 4 Minuten Pause selbst den nächsten (Job `weiter` in `abruf.yml`). Der Zeitplan von
  GitHub ist nur die Sicherung, weil er oft Stunden zu spät auslöst. Anhalten: Workflow „Feeds abrufen“ bei GitHub deaktivieren.
- Feeds ändern: `feeds.json` bearbeiten (`name`, `url`, `seite`).
- Einstellungen in `feeds.json`: `tage` (wie lange Meldungen bleiben), `aehnlichkeit` (0–1, höher = strenger),
  `gruppenfenster_stunden`, `gems_max_pro_woche`.
