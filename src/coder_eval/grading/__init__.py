"""The grading layer: what the criteria decided about the files and the trajectory (arch#grading).

Import from the owning submodule. :mod:`.checkers` holds the protocol, the evidence and the
sequential runner; :mod:`.registry` holds the one declaration of which checker serves which
YAML ``type``; :mod:`.grade` folds the results into a :class:`~coder_eval.schema.records.grade.Grade`.
"""
