# Booking extension: investigated, not enabled

The current monitor checks availability only. It preserves the browser/proxy
session that reports possible availability and stops other sessions. No booking
code has been enabled by this investigation.

## Reinspection — 10 November 2026

Attempted to open the official root page in Chrome and the in-app browser.
Chrome automation failed before page inspection; the in-app navigation and
subsequent inspection timed out. The web reader could not retrieve either the
root page or the previously observed shared JavaScript URL. These failures do
not establish a new site version or a change in its booking behavior.

Reinspected all saved HTML under `tmp/cita-diagnostics/`. The captures establish
the availability request and include the office-selection handler described
below, but contain no offered-date, verification, or final-confirmation form.
In `fixed/05.html`, `enviar()` reads `idSede`, rejects an empty selection, then
sets `document.procedimientos.action` to `acVerFormulario` and submits it.
There is no actual `idSede` control in that captured no-availability page, so
this handler is a template branch rather than an executable booking opportunity.

Frontend inspection can establish field names, validation and form navigation
when those pages are available. It cannot alone establish whether the server
accepts a reservation, when it creates a hold, or whether an appointment remains
available at confirmation. None of those behaviors was verified in this pass.
The current manual booking page therefore remains the supported handoff.
No applicant data was submitted and the paused monitor was not resumed.

### Successful Chrome Sources inspection later that day

The user pointed to an existing Chrome tab at `acCitar` with DevTools Sources
open. Native Chrome UI inspection succeeded. The page displayed a final
no-appointments message (application version 7.53). Opening the `acCitar`
document in Sources showed `Content unavailable. Resource was not cached`.
The shared application script was available, however, and was exported using
DevTools **Save as…** into:

`tmp/cita-diagnostics/icp-7.37-live-2026-11-10.js`

This is a new export from the user's loaded Chrome resource, not one of the
earlier HTML captures. The file is 27,275 bytes, SHA-256
`f9995f7b909c3086fb972ae1e515a5a31856ea70fc01ca55573450d57cf15328`.
Its observed source URL is the shared script URL documented below, version
query `V 7.53`. The script was read statically, not executed locally or modified
in the browser.

Named functions include `validaDNI`, `validaNIE`, `validaNIE2008`, `validaCIF`,
`isEmail`, `esEmailCorrecto`, `validaFecha`, `validarCampoGeneral`, navigation
helpers and dialog helpers. No named offered-slot selection, SMS verification
or final booking-confirmation handler was found in this shared file. Literal
route strings include `acEntrada`, `acOpcDirect`, and `acAnularReserva`.
`goAc_anularreserva()` sets the first form action to `acAnularReserva` and
submits it; it was not invoked. Its presence does not identify the creation
endpoint or prove when an appointment hold is created.

Together with the earlier page-inline handlers, the evidence suggests that
the remaining booking logic must be inspected in the later page-specific
forms/scripts. Exporting this shared utility script improves source coverage
but does not validate a successful booking. No forms were submitted, no page
was refreshed, and no monitor settings were changed during this inspection.

### Other loaded files inspected in Chrome

Expanded `resources/js/morfos` and inspected the following additional resources:

| Resource | Observed responsibility |
| --- | --- |
| `datepicker.js` | General calendar renderer with configurable `onRenderCell` and `onChange` callbacks; default callbacks do not obtain availability. |
| `morfos.js` | Shared UI framework: accessible menus, dialogs, grids, dynamic script loading, and date-field initialization. The default date callback formats the selected value and hides the widget. Generic AJAX helpers take caller-provided URLs/data. |
| `cookielawinfo.js` | Cookie-consent banner rendering and consent-state helper code. Actual browser cookie values were not inspected. |
| `jquery-confirm.js` | General `confirm`, `alert`, and `dialog` UI APIs; the name does not mean appointment confirmation. |

The calendar and UI framework were exported from Chrome Sources into
`tmp/cita-diagnostics/datepicker-live-2026-11-10.js` (18,291 bytes) and
`tmp/cita-diagnostics/morfos-live-2026-11-10.js` (57,779 bytes).
Static searches of both complete exported files found none of
`acOfertarCita`, `acVerificarCita`, `acVerFormulario`, `txtCodigoVerificacion`,
`txtTelefonoCitado`, or `idSede`, and no quoted route of the form `acX...`.

Chrome's cross-file regex search for those six terms also reported no matches
in the sources available to its search. This does **not** cover uncached HTML,
unloaded later-page scripts, or obfuscated dynamically constructed strings.
No page-specific offered-slot or verification file was visible in the expanded
official `resources/js` tree on the current no-slot page. The remaining booking
requests therefore remain unverified; generic date-picker code is insufficient
to infer a reservation payload or claim that booking has been tested.

### Broader URL and request-destination inventory

Searched all 18 saved diagnostic HTML files and the three complete JavaScript
files exported from Chrome. The HTML scan covered `href`, `src`, form `action`
and inline action assignments. The JavaScript scan covered absolute/relative
URL strings, form destinations, window navigation, script loading and
AJAX/get/post/fetch/XHR/WebSocket/beacon references.

Resolved the shared ICP script's string-table lookups statically: parsed the
literal table, validated its rotation against the numeric checksum, and
substituted 360 lookup calls through 42 aliases. The remote script was not
executed. Analysis text is saved as
`tmp/cita-diagnostics/icp-7.37-live-2026-11-10.resolved.txt`.

Additional decoded destinations are `salir?url=...`, `salirSede`, `salirInicio`,
`volverPortada`, `volverInfo`, `acEntrada`, `acOpcDirect`, and
`acAnularReserva`. There is also a constructed helper-page path under
`/icpplus/jsp/capas/`. None establishes a create/confirm-booking request.
The cancellation helper explicitly posts a form to `acAnularReserva`; do not
mistake it for appointment creation or invoke it for validation.

Earlier HTML also exposes `acBuscarCita`, `acBuscarCitaAnular`, and
`acBuscarCitaExpediente` in menu handlers, alongside the previously documented
`acCitar` and `acVerFormulario`. These are observed form routes rather than a
verified standalone JSON API.

The Morfos framework obtains request destinations from caller configuration
(`self.datos.url`, `d.jsonurl`, `d.url`, `b.url`) or the current form/link
attributes. Its presence does not reveal those runtime values. A calendar
plugin supplies rendering/callbacks, not the reservation request. No final
booking-creation endpoint was identified within this inspected material.

A sanitized destination inventory (queries, fragments and session suffixes
omitted) is saved in `tmp/cita-diagnostics/source-url-inventory-2026-11-10.json`.
This inventory is limited to available source, not every endpoint on the
server. No discovered endpoint was probed or submitted as part of this scan.

## Evidence and limits

The University of Navarra's 2025–2026 fingerprint appointment guide includes
Madrid CNP AVDA POBLADOS, date selection, verification, final confirmation and
receipt download:
https://www.unav.edu/documents/10162/176526739/cita-huellas-esp-agosto-5.pdf

The guide describes a five-minute selection window and SMS confirmation. These
are documented examples, not verified current behavior for every office. Do not
hard-code their timers or assume that Madrid and Barcelona require the same
verification. Live booking screens and selectors have not been inspected.

## Proposed workflow

1. Keep the winning browser, proxy, cookies and applicant flow. Never migrate a
   detected opportunity to another browser or proxy.
2. Acquire one persistent booking lock for the applicant. Keep the remaining
   monitor sessions stopped while this attempt is active.
3. Read the offered offices, dates and times from the live page. Match only
   explicitly configured acceptable offices and dates; no implicit selection of
   another province. Stop on unknown pages or ambiguous options.
4. Fill separately configured booking phone/email after the user authorizes their
   submission. Do not infer contact details from SMTP settings or forwarded PDFs.
5. Handle any verification presented by the site. Pause for user participation
   where required; do not bypass CAPTCHA, SMS, Cl@ve or access rejection.
6. Before confirmation, validate applicant, province, office, procedure, date and
   time against the approved booking rules. A detected slot is not a reservation.
7. Confirm only within an explicit booking authorization. If submission times out,
   mark the outcome unknown and inspect confirmation/consultation before retrying.
   Never blindly submit twice or cancel another appointment.
8. Mark booked only after the official confirmed-appointment page provides its
   reference. Save the receipt privately and keep monitoring stopped.

## Required configuration before activation

- User preference confirmed on 9 November 2026: either Madrid or Barcelona.
  Acceptable appointment dates/times, office restrictions and booking contact
  details remain unspecified. This preference does not enable booking or
  authorize submission of contact details.
- Applicant and explicit authorization to make one appointment.
- Permitted province/offices and acceptable date/time range, including lead time.
- Applicant's authorized contact phone and email.
- Availability for any verification step and handling of an unknown outcome.

## Dashboard additions

Show separate states: availability detected, preparing booking, verification
required, ready to confirm, confirmation pending, booked, unavailable, and outcome
unknown. Show the selected office/date/time and an action to open the preserved
browser. Keep receipt and applicant data private. Booking stays disabled until
configured and explicitly enabled.

## Validation before activation

Use local fixtures to test option matching, session preservation, duplicate
prevention, verification pauses, expired availability and uncertain submissions.
Validate actual page controls during an authorized live opportunity. Do not make
dummy reservations or send test alerts to third parties.

## Source inspection — 9 November 2026

Inspected saved official HTML in `tmp/cita-diagnostics/fixed/01.html` through
`05.html` and the earlier `tmp/cita-diagnostics/8/` captures. These establish
client form actions, not a recorded successful booking transaction. Session
identifiers and hidden-field values are deliberately omitted here.

| Step | Observed form action | Evidence |
| --- | --- | --- |
| Procedure selection | POST `acInfo` | `fixed/01.html`: fields `sede`, `tramiteGrupo[0]`, `subtramite` |
| Information/entry | POST `acEntrada` | `fixed/02.html` |
| Applicant validation | POST `acValidarEntrada` | `fixed/03.html`: `rdbTipoDoc`, `txtIdCitado`, `txtDesCitado`, `txtPaisNac` |
| Request availability | POST `acCitar` | `fixed/04.html`: `enviar("solicitud")` changes `document.procedimientos.action`, then submits the form |

The menu's default form action is `salirInicio`; reading that attribute alone
would misidentify the request. Its JavaScript handler determines the action.
The captures also contain opaque hidden fields whose names change between
pages. Their exact server-side purpose has not been established; do not assume
that an old payload or a standalone endpoint call is sufficient.

`fixed/05.html` includes a function that reads `idSede` and submits to
`acVerFormulario`, but the captured page has no corresponding office selector.
Treat this as a template-code clue, not proof of an available office or of the
current booking sequence.

The observed shared script URL is
`https://icp.administracionelectronica.gob.es/icpplustieb/resources/js/icp-7.37.min.js?v=V%207.53`.
A read-only GET returned an access-rejection HTML document, not JavaScript.
No further requests were made to get around that rejection.

Still unverified: date/time selection payloads, contact-data submission,
verification request/response fields, final reservation endpoint, and receipt
retrieval. Obtain these from an actual available-slot page in the preserved
browser session. Inspect its forms and handlers before any action; record only
sanitized field names and endpoint paths. Do not infer endpoints from names or
send speculative booking requests. No booking request was submitted during
this inspection, and no monitor configuration was changed.

## Additional public client-code evidence

The public client template at
https://github.com/cita-bot/cita-bot/blob/master/bcncita/template/autofill.mako
contains these later-page handlers:

| Page | Client behavior shown |
| --- | --- |
| `acCitar` | Select office using `idSede`, then `btnSiguiente` |
| `acVerFormulario` | Fill `txtTelefonoCitado`, `emailUNO`, `emailDOS` |
| `acOfertarCita` | Stop automatic navigation and alert |
| `acVerificarCita` | Stop automatic navigation |

This is third-party client code, not current official source or a successful
transaction trace. It does not establish the final reservation request,
verification payload, or whether an intermediate step temporarily holds a slot.
The 2020 example at
https://gist.github.com/veralimita/e48d6b41943237d916e26b4389e5719b
independently mentions the contact and offer pages, but is historical evidence.

Use these names only as inspection leads. Before implementing any booking
actions, validate current forms and handlers in the winning browser, including
where appointment selection first creates a hold. Do not copy the examples'
rapid retries, random office choice, or shortcut navigation. Existing monitor
timing, session handling and stop behavior remain in force.
