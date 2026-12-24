# Private teacher preset

This fork appends tutoring guidance in `src/freefall/brain/prompt.py`, inside `system_prompt`, after the mode-specific prompt is selected. It therefore applies in Guide and other modes.

The teacher is configured for linear algebra, discrete math, and introduction to computer science. It guides the learner step by step, uses hints and explanations, checks reasoning, and adapts to the learner. It can provide a full solution when asked.

## Course library

The optional [course library](docs/course-library.md) does not change this prompt. In Guide mode, matching passages from files you added arrive in the request, labelled as untrusted reference text.

## Updating the preset

Edit the `TEACHER_PRESET` text in `src/freefall/brain/prompt.py`, then commit the change. Use the upstream README for building and running the source. A GitHub edit does not automatically update an already installed app.

The installed macOS app was changed separately in its bundled `prompt.py` and restarted. Back up that file before editing it; restart Freefall after a local change. An app update or reinstall may replace the bundled edit.

This fork is public. Keep private course materials out of it unless you intend to publish them.
