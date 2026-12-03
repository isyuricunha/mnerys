"""Conservative boundary for automatic reuse of private-profile transcripts.

A later turn can quote or paraphrase the output of an earlier profiled turn.
Once a transcript contains a profiled turn, its remaining lineage is not a
source for automatic learning, titles or utility-model summaries. This does
not remove messages from ordinary foreground conversation history.
"""

PRIVATE_PROFILE_LINEAGE = "private_profile_lineage"


def has_private_profile_lineage(messages) -> bool:
    for message in messages or ():
        metadata = message.get("metadata") if isinstance(message, dict) else getattr(message, "metadata", None)
        if isinstance(metadata, dict) and metadata.get(PRIVATE_PROFILE_LINEAGE) is True:
            return True
    return False
