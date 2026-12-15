"""Render components for the DineWise UI.

Each module is split the same way: pure functions that turn contract models into display
values, and thin `render_*` functions that put them on screen. The split exists so the parts
worth testing — which allergen kinds may be offered, how a `CALL_TO_CONFIRM` cell is
presented, what the running cost adds up to — are testable without a browser.
"""
