# MajiLinda 💧

**MajiLinda** (Kiswahili: *maji* = water, *linda* = protect, roughly "guard the water")
is a low-cost water-quality and leak-watch system for MOWASCO and the communities of
**Changamwe and Jomvu, Mombasa**. It targets Challenge 2 (Urban Water Resilience and
Sewage Pollution Control).

## What problem it addresses

In Changamwe and Jomvu, piped supply is intermittent. When pipes go empty, the pressure
drops and they can draw in sewage and groundwater through leaks. Residents then
receive dirty water or no water at all, and buy from vendors at high prices.
MajiLinda connects the three signals that are usually kept apart:

| Signal | Source | Cost |
|---|---|---|
| **Pipe pressure and DMA inflow** | ESP32 + 2G sensor nodes (about US$60–90 each) | low |
| **Water quality** (turbidity, TDS/salinity, pH; chlorine and E. coli via field kits) | Sensor nodes, plus kiosk operators sending `PIMA …` SMS from DPD/H₂S test kits | very low |
| **Community reports** (no water, dirty water, leaks, vendor prices) | SMS and USSD in Kiswahili or English, usable on any feature phone | free to the user* |

\*If the SMS shortcode or USSD code is zero-rated through Africa's Talking.

## What it does

- **Leak localization from a handful of sensors.** A burst causes the largest pressure
  drop near the leak. MajiLinda searches every pipe in 10 m steps and fits a decay model
  to the drops seen at the sensors. In the demo, with 8 sensors on a network of about
  12 km, it picks the correct pipe and places the burst within about 60 m.
- **Telling rationing from bursts.** If pressure falls everywhere at once, MajiLinda
  treats it as a supply interruption, not a leak. Subscribers get an SMS when water
  stops and when it returns ("Yakirudi, yaache yatiririke kidogo na chemsha…": when it
  returns, let it run a little and boil it).
- **Minimum night flow (2–4 am) per DMA.** This estimates how many m³ per day are lost
  and raises an alert when leakage rises against the previous nights.
- **Water-quality rules** based on KS EAS 12 and WHO limits. If the water is cloudy
  *and* has no chlorine, MajiLinda flags likely sewage intrusion. High TDS flags
  seawater intrusion into boreholes, which happens in Jomvu and Miritini.
- **Community alerts.** People subscribe with `JIUNGE <eneo>` ("join <area>"). When
  water becomes unsafe, everyone subscribed in that ward gets an SMS telling them to
  boil it. When 3 or more different people report dirty water in 24 hours, an alert
  goes out even before a lab confirms it.
- **Vendor price tracking.** `BEI 50 Jomvu` records that a 20 L jerrycan costs KES 50.
  This turns the hidden cost of outages into evidence for advocacy.
- **Bilingual dashboard** (Kiswahili/English) that loads in under 20 KB with no
  external libraries. It works on a slow connection and offers a table view.
- **Privacy:** reporters' phone numbers are stored only as salted hashes and masked
  strings. Full numbers are kept only for people who chose to subscribe.



