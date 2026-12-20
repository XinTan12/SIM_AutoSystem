"""Shared confirmation colors for device and output buttons."""


def set_confirmed_button_style(button, active: bool) -> None:
    """Match the SIM Camera connection colors, not the button's checked state."""
    color = "#4EEE94" if active else "#E1E1E1"
    style = f"background-color: {color}"
    if button.styleSheet() != style:
        button.setStyleSheet(style)
