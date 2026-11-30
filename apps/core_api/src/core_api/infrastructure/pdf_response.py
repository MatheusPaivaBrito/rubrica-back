from fastapi.responses import StreamingResponse
from starlette.types import Send


class PDFStreamingResponse(StreamingResponse):
    async def stream_response(self, send: Send) -> None:
        # Give storage and integrity errors a chance to return an HTTP status
        # before the response headers commit the download.
        chunks = self.body_iterator
        first_chunk = await anext(chunks, None)
        if first_chunk is not None:
            async def with_first_chunk():
                yield first_chunk
                async for chunk in chunks:
                    yield chunk

            self.body_iterator = with_first_chunk()
        await super().stream_response(send)
