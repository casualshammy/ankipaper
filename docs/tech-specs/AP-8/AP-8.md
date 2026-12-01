# AP-8: Card rescheduling functionality

### Problem

Sometimes the Good/Hard/Again answer options are not enough. For example, a card has all three intervals equal to the maximum period (say, 6 months), but the user *slightly* forgot the card and wants to see it more often for a while. At the same time, the Again answer is excessive — the user remembers the card, but considers the current intervals too long. In other words, we need to explicitly set an interval for a specific card, using the built-in Anki mechanism.

AnkiDroid example:
![alt text](image.png)

---

## Solution

We need to add a new block of buttons to the back page of the review. It must be placed at the very bottom.
![alt text](image-1.png)

The block must have a visible border. The block must be visually separated by several (6-10) pixels from the button above it. Title: "Reschedule". 3 buttons: "7 days", "30 days", "60 days". On click, the card is sent to the queue with the given interval, and its intervals are reset to the specified one (equivalent to the "!" symbol in AnkiDesktop); the user is then shown the next card in the review.
