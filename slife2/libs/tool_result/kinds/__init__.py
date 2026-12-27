"""The `messages.tool_result` kinds, one package each.

A kind package is self-contained: it imports the contract, the shared harness
layer and its own modules, and no other kind.  `slife2.libs.tool_result.registry`
is the only shared module that names a kind package, and it imports lazily.
"""
