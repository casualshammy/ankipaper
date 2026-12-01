"""Rescheduling a single card to a fixed interval."""

from __future__ import annotations

import anki.collection
from anki.cards import CardId

from app.domain.scheduler import card_deck_matches_or_descends, get_card_or_raise
from app.storage.account import Account

_RESCHEDULE_DAYS: tuple[int, ...] = (7, 30, 60)
"""Intervals offered by the Reschedule block, in days."""


def reschedule_card(
  _: Account,
  col: anki.collection.Collection,
  deck_id: int,
  card_id: int,
  days: int,
) -> None:
  """Schedules the card to be due in ``days`` days and resets its interval.

  Args:
    col: open collection.
    deck_id: id of the deck containing the card.
    card_id: id of the card to reschedule.
    days: number of days from today; one of :data:`_RESCHEDULE_DAYS`.

  Raises:
    ValueError: if ``days`` is not an allowed interval, or the card
      does not exist, or does not belong to the specified deck.
  """

  if days not in _RESCHEDULE_DAYS:
    raise ValueError(f"Unsupported interval: {days}")
  
  card = get_card_or_raise(col, card_id)
  if not card_deck_matches_or_descends(col, int(card.did), deck_id):
    raise ValueError(f"Card {card_id} does not belong to deck {deck_id}")

  col.sched.set_due_date([CardId(card_id)], f"{days}!")
