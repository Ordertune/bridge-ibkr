# Änderungsprotokoll der IBKR-Bridge

Die Bridge dient zwei Plattformen mit eigener Server-Seite:

- **interactive.ordertune.com** (Privatkunden, Spec-Reihe T1-X, Repo `Ordertune/interactive.ordertune.com`)
- **interactive.orderdynamics.io**, bis 12/2026 advisory.orderdynamics.io (Beraterfirmen, Spec-Reihe ADV-X,
  Repo `Ordertune/advisory.orderdynamics.io`)

Beide Projekte entwickeln an der Bridge. Dieses Protokoll ist der Ort, an dem jede Seite erfährt, was die andere
geändert hat und ob sie selbst etwas nachziehen muss.

## Regeln

- Jeder PR, der das Verhalten der Bridge ändert, trägt hier einen Eintrag unter **Unveröffentlicht**. Ein Release
  macht daraus einen Abschnitt mit Version und Datum.
- Jeder Eintrag nennt die Spec-Nummer (T1-X oder ADV-X) und hat die Zeile **Server-Seite** mit drei Angaben:
  - *interactive:* nichts nötig / nötig (was, PR) / erledigt (PR)
  - *orderdynamics:* nichts nötig / nötig (was, PR) / erledigt (PR)
  - *Mindestversion:* ob eine Plattform ab jetzt eine höhere Bridge-Version voraussetzt
- Steht bei einer Plattform „nötig“, legt der PR-Autor dort einen Hinweis an (Spec oder Issue) und verlinkt ihn hier.
  Ist es nachgezogen, wird „nötig“ zu „erledigt“ mit PR-Verweis.
- Vor jeder Arbeit an der Bridge oder an der Bridge-API einer Plattform dieses Protokoll lesen.
- Auch inhaltliche Neuerungen, die für die andere Plattform nützlich sein können, gehören hierher
  (Zeile **Auch interessant für**), selbst wenn technisch nichts nachzuziehen ist.

Stand der Plattformen (17.12.2026): interactive ist auf 0.38.4 nachgezogen. orderdynamics ist eine Kopie von
interactive vom 01.12.2026; ADV-23 Schnitt 1 (advisory PR 43) zieht T1-499, T1-520 und T1-527 nach, der Rest von
0.38.1 bis 0.38.4 folgt.

## Unveröffentlicht

- **Anleitungslinks auf ordertune.com/help** (J C 18.12.2026, T1-530). docs.ordertune.com wird abgeschaltet und leitet
  per 301 auf die Hilfe der Website (www OTW-82). Linux-Installer, systemd-Unit (`Documentation=`) und Release-Text
  nennen jetzt `https://ordertune.com/help/brokers/` direkt. Ältere Installationen behalten den alten Link; die
  Weiterleitung fängt ihn auf. Kein Verhaltenswechsel.
  - Server-Seite: interactive erledigt (Links der App, PR 757) · orderdynamics nichts nötig · Mindestversion unverändert

## 0.39.0 (17.12.2026, Tag `v0.39.0` setzt J C)

- **Tagesgrenze der Notbremse entfällt** (Entscheid J C 17.12.2026, T1-527/ADV-23). `MAX_ORDERS_PER_DAY` stoppte
  bei vielen Signalen echte Orders (08.12. alle 32 Ausstiege, Spitzen von 385 Orders am Tag) und schützte gegen
  einen übernommenen Server kaum. Die Wertgrenze je Order (`MAX_ORDER_VALUE_PCT`, `MAX_ORDER_VALUE_USD`) bleibt.
  Ein `MAX_ORDERS_PER_DAY` in einer alten `bridge.env` wird ignoriert; der Zähler bleibt nur als Auskunft.
  - Server-Seite: interactive nichts nötig (Gegenstück T1-527: Herzschlag kürzt zu lange Auftragsberichte statt
    abzulehnen, eigener Ratentopf; PR 750) · orderdynamics nichts nötig für die Notbremse, Herzschlag-Teil in
    ADV-23 Schnitt 1 (advisory PR 43) · Mindestversion unverändert
  - Auch interessant für: beide Plattformen gleich, die Bridge ist dieselbe.
- Dieses Protokoll und die PR-Vorlage (ADV-23). Kein Verhaltenswechsel.

## 0.38.4 (16.12.2026)

- Herzschlag auch mitten in großen Stapeln; Bericht bis 1000 offene Orders statt 250 (T1-525).
  - Server-Seite: interactive erledigt (Schranke im Herzschlag auf 1000) · orderdynamics erledigt mit advisory PR 43
    (Schranke 5000, längere Berichte werden gekürzt; ADV-23 Schnitt 1) · Mindestversion unverändert

## 0.38.3 (15.12.2026)

- Storno aus `reqCompletedOrders` gilt als belegtes Ende (`broker_confirmed_end`), erneutes Senden wird nicht mehr
  gesperrt (T1-522).
  - Server-Seite: interactive erledigt · orderdynamics prüfen (ADV-23) · Mindestversion unverändert

## 0.38.2 (09.12.2026)

- Statusmeldungen gehen bei Ratenbegrenzung nicht verloren: Nachholen, `Retry-After` bei 429, höchstens 30
  Meldungen je Abgleichsrunde (T1-499).
  - Server-Seite: interactive erledigt (eigener Ratentopf für Statusmeldungen) · orderdynamics erledigt mit advisory PR 43,
    Topf wächst dort mit den Depots des Logins ·
    Mindestversion unverändert
- Frist der Zugriffsmessung als Zeitpunkt verglichen (T1-405). Server-Seite: nichts nötig.

## 0.38.1 (08.12.2026)

- Notbremse zählt eine Klammer einmal und Ausstiege nie; Zähler überlebt den Neustart; Standard 200 Orders je Tag
  (T1-494, T1-495).
  - Server-Seite: interactive erledigt (Anzeige der Notbremse-Stopps) · orderdynamics prüfen (ADV-23) ·
    Mindestversion unverändert

## 0.38.0 (04.12.2026)

- Ein Bridge-Login handelt mehrere Konten: `tradingAccountIds[]` in der Herzschlag-Antwort, `accountSnapshots[]`
  je Konto, `order.account` = Zielkonto, fremde Konten `account_mismatch` (ADV-12).
  - Server-Seite: interactive nichts nötig (ohne `tradingAccountIds` bleibt alles wie bisher) · orderdynamics
    erledigt (ADV-12 Schnitt 2) · Mindestversion: orderdynamics braucht 0.38.0 für mehr als ein Konto je Login
  - Auch interessant für: interactive, falls Privatkunden mit mehreren Konten in einem Login handeln sollen
- Mengenprüfung vergleicht Dezimalwerte, wenn der Server `serverRawQty` schickt (T1-481).
  - Server-Seite: interactive erledigt · orderdynamics **nötig**, sendet `serverRawQty` noch nicht (ADV-23) ·
    Mindestversion unverändert

## Ältere Fassungen

Bis 0.37.2 steht der Verlauf in den Commit-Nachrichten und in den Specs von interactive (`features/T1-*.md`).
