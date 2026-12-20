"""Lessons: the Capture step of the learning loop.

* :mod:`capture`: hooks that turn corrections (accept, reject, drag edit,
  chat revision), Teach mode notes and the user's chat text around them
  into lessons, with the grouping rules;
* :mod:`service`: list, read, update and delete lessons for the pages and
  the JSON API;
* :mod:`summary`: a compact text summary of a lesson for agent context;
* :mod:`settings`: the ``lesson_capture`` preferences in ``app_settings``;
* :mod:`text`: explanation extraction from chat text.
"""
