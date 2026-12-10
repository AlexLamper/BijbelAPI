# 📖 BijbelAPI

**Dé #1 Nederlandse Bijbel API voor ontwikkelaars.**

*Een REST API om Bijbelteksten en Nederlandstalige commentaargegevens op te vragen over meerdere ondersteunde vertalingen. Bedoeld voor ontwikkelaars, theologen, studenten, kerken en digitale Bijbelprojecten.*

[Bekijk Bijbel API](https://www.bijbelapi.com)

## Functies

- 🔀 **Willekeurige verzen** ophalen  
- 🔍 **Zoeken in bijbeltekst** over de geladen vertalingen  
- 📚 **Structuuroverzicht** van boeken, hoofdstukken en verzen  
- 📖 **Specifieke verzen of passages** opvragen  
- 📅 **Dagtekst** (optioneel met vaste seed voor herhaling)
- 🧠 **Slim parsen** van complexe bijbelverwijzingen  
- 📝 **Commentaar-endpoint** voor hoofdstukken en verzen (Nederlandstalige bron) 
- 📜 **Belijdenisgeschriften**: de drie oecumenische belijdenissen, Nederlandse Geloofsbelijdenis, Heidelbergse Catechismus, Dordtse Leerregels, Kort Begrip, liturgische formulieren, gebeden en Ziekentroost
- 🎵 **Psalmen in de berijming van 1773** met de Enige Gezangen, per psalm of per vers

## 🌐 API-endpoints


| Methode  | Endpoint                                                    | Beschrijving                                                |
| -------- | ----------------------------------------------------------- | ----------------------------------------------------------- |
| GET      | `/`                                                         | Startpagina met uitleg en link naar documentatie            |
| GET      | `/health`                                                   | Health check                                                |
| GET      | `/api/random`                                               | Willekeurig vers                                            |
| GET      | `/api/verse?book=...&chapter=...&verse=...`                 | Specifiek vers                                              |
| GET      | `/api/passage?book=...&chapter=...&start=...&end=...`       | Meerdere verzen (bereik)                                    |
| GET      | `/api/books`                                                | Alle boeken                                                 |
| GET      | `/api/chapters?book=...`                                    | Hoofdstukken in een boek                                    |
| GET      | `/api/verses?book=...&chapter=...`                          | Versnummers in een hoofdstuk                                |
| GET      | `/api/search?query=...`                                     | Zoeken in bijbeltekst                                       |
| GET      | `/api/daytext?seed=...`                                     | Dagtekst uit een samengestelde lijst (daytext/pool.json), per Amsterdamse kalenderdag; seed=jjjj-mm-dd kiest die dag. Extra veld `verse_end` bij korte passages |
| GET      | `/api/versions`                                             | Beschikbare vertalingen + metadata                          |
| GET      | `/api/chapter?book=...&chapter=...`                         | Hele hoofdstuk                                              |
| GET      | `/api/commentary?source=...&book=...&chapter=...`           | **Pro** - commentaar op een heel hoofdstuk (bijv. `matthew_henry_nl`) |
| GET      | `/api/commentary?source=...&book=...&chapter=...&verse=...` | **Pro** - commentaar op één vers                                      |
| GET      | `/api/study?book=...&chapter=...[&verse=...]`               | **Pro** - OpenVertaling-kanttekeningen (ook SV 1888), kruisverwijzingen, kopjes, samenvatting |
| GET      | `/api/belijdenissen`                                        | Belijdenisgeschriften, formulieren en gebeden met onderdelen en bron |
| GET      | `/api/belijdenissen/{id}`                                   | Heel document, bijv. `heidelbergse-catechismus` (alias `hc`), `ngb`, `dl`, `apostolicum` |
| GET      | `/api/belijdenissen/{id}/{onderdeel}`                       | Eén zondag / artikel / hoofdstuk / formulier, bijv. `/api/belijdenissen/hc/7`, `/api/belijdenissen/ngb/artikel-37` |
| GET      | `/api/belijdenissen/{id}/vraag/{nummer}`                    | Eén catechismusvraag met antwoord en bewijsteksten, bijv. `/api/belijdenissen/hc/vraag/1` |
| GET      | `/api/psalmen`                                              | Beschikbare psalmberijmingen (nu `1773`)                    |
| GET      | `/api/psalmen/{berijming}`                                  | Overzicht: per psalm opschrift, melodie en aantal verzen    |
| GET      | `/api/psalmen/{berijming}/{psalm}[?verzen=1,5]`             | Berijmde psalm (alle of geselecteerde verzen), bijv. `/api/psalmen/1773/42` |
| GET      | `/api/psalmen/{berijming}/{psalm}/{vers}`                   | Eén vers; Ps. 18 vers 0 is de voorzang                      |
| GET      | `/api/psalmen/{berijming}/gezangen/{nummer}[/{vers}]`       | Enige Gezangen 1-12 (Tien Geboden, Lofzang van Maria, ... Avondzang) |
| **POST** | `**/api/parse/reference`**                                  | **Complexe verwijzing parseren (JSON-body)**                |
| **GET**  | `**/api/parse/reference/{ref}`**                            | **Verwijzing via URL parseren**                             |
| **POST** | `**/api/parse/references`**                                 | **Meerdere verwijzingen tegelijk**                          |


De **publieke BijbelAPI** staat in:

- `/docs` – Swagger UI  
- `/redoc` – ReDoc

## Plannen en limieten

| Plan | Prijs | Requests per dag | Extra |
| --- | --- | --- | --- |
| Gratis (geen sleutel nodig) | gratis | 25 per IP | zoeken max. 100 resultaten |
| Hobby | €4,99 / maand | 10.000 | volledige zoekresultaten |
| Pro | €9,99 / maand of €99,99 / jaar | 100.000 | `/api/commentary` en `/api/study` |

Stuur de sleutel mee in de header `x-api-key`. Elke response bevat `X-Plan`, `X-RateLimit-Limit`, `X-RateLimit-Remaining` en `X-RateLimit-Reset` (seconden tot middernacht, Amsterdamse tijd). `/api/search` geeft `X-Total-Count`. Dagtellers staan in MongoDB (`usage_daily`, met TTL), dus ze overleven een deploy.

De belijdenis- en psalmendpoints zijn, net als de bijbeltekst, beschikbaar op elk plan (ook gratis) en tellen mee voor de daglimiet.

Een sleutel zonder actief abonnement (bijv. na opzeggen) valt terug op het gratis plan. Hobby-klanten krijgen bij 80% van hun daglimiet een mail (via Resend, als `RESEND_API_KEY` is ingesteld).

## Slim verwijzingen parsen

De parse-endpoints ondersteunen complexe bijbelverwijzingen die traditionele API’s vaak niet goed aankunnen:

### Ondersteunde verwijzingstypen


| Type                            | Voorbeeld              | Uitleg                                      |
| ------------------------------- | ---------------------- | ------------------------------------------- |
| **Niet-aaneengesloten reeksen** | `Psalm 104:26-36,37`   | Meerdere versbereiken                       |
| **Over hoofdstukken heen**      | `Johannes 3:16-4:1`    | Van het ene hoofdstuk naar het andere       |
| **Alleen hoofdstuk**            | `Filemon 1-21`         | Hele hoofdstuk als bereik                   |
| **Optionele verzen**            | `Lukas 1:39-45[46-55]` | Hoofdtekst plus optioneel blok tussen `[ ]` |
| **Lettersuffix bij vers**       | `Habakuk 3:2-19a`      | Verzen met lettersuffix                     |
| **“Tot einde hoofdstuk”**       | `Jeremia 18:5-end`     | Van dit vers tot het eind van het hoofdstuk |


### Voorbeelden

```bash
# Eén complexe verwijzing (GET)
curl "https://bijbelapi.com/api/parse/reference/Psalm%20104:26-36,37?version=ov"

# Parse via POST met gekozen vertaling
curl -X POST "https://bijbelapi.com/api/parse/reference" \
  -H "Content-Type: application/json" \
  -d '{"reference": "Lukas 1:39-45[46-55]", "version": "ov"}'

# Meerdere verwijzingen
curl -X POST "https://bijbelapi.com/api/parse/references" \
  -H "Content-Type: application/json" \
  -d '{"references": ["Psalm 104:26-36,37", "Jeremia 18:1-11"], "version": "sv"}'
```

### Responsvoorbeeld

```json
{
  "reference": "Psalm 104:26-36,37",
  "parsed": true,
  "book": "Psalms",
  "chapter": "104",
  "verses": [
    {"verse": "26", "text": "…"},
    {"verse": "27", "text": "…"}
  ],
  "formatted_text": "26 … 27 …"
}
```

## Ondersteunde vertalingen

Huidige vertaalcodes:

Nederlands:

- `sv` (Statenvertaling)
- `hs1917` (De Heilige Schrift 1917)
- `canisius` (Canisiusbijbel)
- `ov` (OpenVertaling, hedendaags Nederlands in de lijn van de Statenvertaling, incl. apocriefe boeken; CC0, bron: [openvertaling.nl](https://openvertaling.nl); alias `openvertaling`)

Overige talen: `web`, `kjv` (Engels), `luth1912` (Duits), `lsg1910` (Frans), `blivre` (Portugees), `rv1909` (Spaans).

Commentaren:

- `matthew-henry` (Bijbelcommentaar)
- `calvijn` (Bijbelcommentaar van Johannes Calvijn in het Nederlands, `calvijn_nl` — eigen vertaling van de publiek-domein Calvin Translation Society-uitgave; wordt hoofdstuk voor hoofdstuk aangevuld, nog niet vertaalde hoofdstukken tonen een tijdelijke melding)

## Belijdenisgeschriften en psalmen

Alleen teksten in het publiek domein, in de oude spelling van de gebruikte drukken; moderne bewerkingen (Psalmen 2013, Liedboek, hertalingen) zitten er niet in. Elk databestand (in `bijbelapi-data`) bevat bron, uitgave, rechten en een verificatieblok; de scripts staan in `bijbelapi-data/scripts/belijdenissen/` en `scripts/psalmen/`.

| Document | Bron | Controle |
| --- | --- | --- |
| Apostolische Geloofsbelijdenis, Geloofsbelijdenis van Nicea, van Athanasius | A. Kuyper, *De Drie Formulieren van Eenigheid* (1898), archive.org `dedrieformuliere1898kuyp` | 100% van de woorden bevestigd door de OCR van zeven scans van drukken 1883-1913 |
| Nederlandse Geloofsbelijdenis (37 artikelen), Dordtse Leerregels (5 hoofdstukken met verwerping der dwalingen en Besluit) | Kuyper 1898 (Besluit: 1894) | 99,98% |
| Heidelbergse Catechismus (52 zondagen, 129 vragen, met bewijsteksten), Kort Begrip, Ziekentroost | kerkboek Gereformeerde Kerken, Middelharnis 1898 / Maassluis 1913, archive.org `deberijmdepsal00gere` | 99,96% / 100% / 100% |
| Liturgische formulieren (8), christelijke gebeden (15) | idem, Liturgie naar de Dordtse tekst van 1619 | 99,96% / 99,89% |
| Psalmen (berijming 1773, 150 psalmen) en Enige Gezangen (12) | DBNL, diplomatische editie van de uitgave 1774 (auteursrechtvrij) | vers voor vers vergeleken met de GBS-tekst (zelfde aantal verzen en regels overal, 97,7% woordovereenstemming na spellingsnormalisatie) en met de psalmen in drie kerkboekdrukken 1897-1913 (99,0% bevestigd); 18 zetfouten verbeterd, elk gedocumenteerd |

De teksten van de belijdenissen zijn overgenomen uit de geverifieerde Bronnen-bibliotheek van BijbelStudie (meerdere scans per teken tegen elkaar gestemd, verschillen op de paginabeelden gecontroleerd) en voor de API opnieuw tegen de scans gecontroleerd; daarbij is één tikfout verbeterd (afsnijdingsformulier: "hardnekkig en onboetvaardig").

## Verdere uitbreiding

Geplande richtingen:

- Meer Nederlandse en meertalige bijbeldatasets toevoegen.
- Technische en productdocumentatie verder verbeteren.
- Meer tooling rond databeheer, transformatie en validatie.

## Licentie

Deze API staat onder de [MIT-licentie](LICENSE).

## Contact

- GitHub: [@AlexLamper](https://github.com/AlexLamper)
- Mail: `info@bijbelquiz.com`
- BijbelAPI: [https://bijbelapi.com](https://bijbelapi.com)

## 📌 Versie

**Huidige versie:** `v1.2`
