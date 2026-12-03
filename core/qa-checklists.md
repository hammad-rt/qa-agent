# QA checklists (core, app-agnostic)

Picked per case by `agent_tester/facts_pick.checklists`: a section is added to the tester's (or the case writer's)
instructions only when a word on its `Triggers:` line appears in the case text. Each section is a prompt for what to
look at, never an expected result: the ticket and design acceptance criteria say what is right. Nothing about one
project belongs here; project specifics go in the pack's facts.md.

## Round trip and re-entry
Triggers: currency, convert, conversion, toggle, recalculate, recalculation, derived, calculated, edit, reopen, re-save, resave, save, quantity, qty, revert, change
- A derived value tested only on its first save proves little. Set it, change a driver (currency, quantity, a switch), change it back, save, reopen and read it again: it must equal the first value exactly, with the same formatting.
- Paired fields (a value and its companion in another currency or unit) must still agree after the round trip and after every re-save. Compare the numbers before and after, digit for digit.
- Rounding done on each conversion is the usual cause of drift: look for a value that moves by a cent or a unit per round trip.
- Start from a known base, change one driver, check, return to base, and confirm the base is unchanged. Repeat per important driver.

## Follow the number
Triggers: total, price, amount, cost, fee, balance, discount, tax, invoice, order, cart, checkout, payment, receipt, email, pdf, value
- Follow the same number through every place it appears: entry, cart, checkout, confirmation, email, back office record, invoice or PDF, and any companion-currency field. The value and its formatting must agree everywhere.
- Recompute totals yourself with calculate(); never trust a screen to add up. Read the back-office record for money, not only the portal.
- Paired fields must agree on every surface. If two screens show the same amount differently, that is a finding unless a written rule says the difference is intended.

## Money and locale display
Triggers: currency, usd, kes, eur, price, money, amount, decimal, format, locale, date, phone, address, name, language, unicode
- Decimals match the currency (none for yen, two for dollars) and must not appear or vanish after a reload or round trip. Grouping and decimal marks follow the locale; the same amount must not show in two formats on one screen or across portal, back office and PDF.
- Dates: do not assume day-month or month-day order; impossible dates are rejected. Names, addresses and phone numbers accept apostrophes, hyphens, accents and more than one given name.
- Ordinary Unicode survives the trip into the back office with no mojibake.

## Overlay, not reflow
Triggers: dropdown, popover, panel, change, edit link, picker, autocomplete, suggestion, menu, tooltip, modal, drawer, toast, address, open, expand
- A control that opens a floating layer (dropdown, picker, "Change" or "Edit" panel, suggestions, tooltip) should float over the page, anchored to its trigger. The header, filters, cards and totals below must not move when it opens or closes, and no gap may remain after it closes.
- Measure the position of content under the trigger before and after opening. An in-flow panel that pushes the page down is a bug, unless the design or ticket calls for an inline accordion.
- Check it at phone width too: the layer fits the viewport, scrolls inside itself, and closes on outside click or Esc.
- If a knowledge note says the panel shipped in flow, that describes how it shipped, not what is accepted: the ticket and design win.

## Visual stability
Triggers: load, loading, banner, skeleton, image, lazy, widget, chat, cookie, sticky, layout, shift, page, screen, scroll
- Content already on screen must not jump on first load, after scroll, or when a banner, chat widget, lazy image or font arrives. A movement with no click just before it is a bug. Skeletons match the final layout.
- Sticky bars, cookie banners and chat widgets must not cover buttons, prices or form fields.

## Element states
Triggers: button, link, input, field, form, select, checkbox, toggle, tab, card, hover, focus, disabled, loading, error, empty, state, click
- For each interactive element on the screen check rest, hover, keyboard focus, pressed, selected, disabled (with a reason), loading (repeat clicks blocked), success, error and empty.
- Hover must not shift layout; nothing clickable lacks a visible hover, focus or pointer cursor; hover-only information needs a touch equivalent.

## Breakpoints
Triggers: responsive, mobile, tablet, desktop, phone, breakpoint, width, viewport, layout, design, portal
- Check the screen at 320, 375, 414, 768, 1024, 1280, 1440 and 1920 wide: no horizontal scroll, nothing clipped or overlapping, menus work, prices and totals are not truncated, tap targets are about 44 pixels, the keyboard does not hide the active field or submit button.
- Record a screen by width result. A width with no design is "no design", not a mismatch. When the cases file names fewer widths, check those and say which were not tested.

## Accessibility basics
Triggers: form, login, input, field, button, link, image, icon, error, label, keyboard, focus, modal, checkout
- Tab through every control in reading order; focus is always visible and never hidden behind a sticky bar; Esc closes layers and returns focus to the trigger.
- Icon-only buttons have names; fields have visible labels; error and required state do not rely on colour alone; zoom to 200 percent keeps the page usable.
- Password and code fields allow paste.

## Forms and validation
Triggers: form, validation, validate, required, invalid, submit, input, field, error, paste, limit, threshold, minimum, maximum, boundary
- Test exactly at a limit and just past it. Empty, spaces only, very long, negative, decimal and pasted values: the typed values stay after a failed submit, the message says what is wrong and how to fix it, and a silent rejection is a finding (read the stored value after a reload).
- Typing and pasting the same value must validate and save the same way. The server must enforce the same rules as the screen.

## Cross-browser
Triggers: browser, safari, firefox, chrome, ios, android, date picker, native, mobile
- Run the critical flow in a second engine if the run offers one. Native date and number inputs, viewport height on phones and sticky bars over the keyboard differ by engine. Say which engines were not tested.

## Reading knowledge notes
Triggers: flow, lifecycle, status, order, payment, edge, troubleshooting, kb, note, known, shipped
- Lifecycle, flow, edge-case and troubleshooting notes are a map for building complete paths (the states, the order, where to look), not an oracle for expected results. Expected results come from the ticket and design.
- A note that only says how something shipped does not make it correct. If the page matches the note but contradicts the ticket or design, report the contradiction.
