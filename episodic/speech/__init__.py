"""Speech synthesis contracts and ports.

This package is the domain boundary for provider-neutral speech synthesis. It
contains :mod:`episodic.speech.contracts`, whose facade exports the request,
submission, result, usage, failure, digest, and conformance values that
``TTSPort`` adapters and callers share. Adapters implement
:class:`episodic.speech.contracts.ports.TTSPort`, returning the contract values
defined here; callers validate requests and apply the caller-side conformance
policy from the same package. Keeping the package split from adapters keeps
provider wire names and HTTP details out of the domain model.
"""
