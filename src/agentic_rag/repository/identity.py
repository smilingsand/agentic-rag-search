"""Query identities are independent of legacy classification/path hashes."""
from typing import Annotated
from pydantic import Field

DocumentId = Annotated[str, Field(strict=True,min_length=1,max_length=256,
                                 pattern=r'^[^\s/\\:\x00-\x1f]+$')]
