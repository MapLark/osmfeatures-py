FROM node:22-slim AS preview

WORKDIR /preview

COPY src/osmfeatures/mcp/preview/package.json src/osmfeatures/mcp/preview/package-lock.json ./
RUN npm ci
COPY src/osmfeatures/mcp/preview/ ./
RUN npm run build

FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md LICENSE hatch_build.py ./
COPY src ./src
COPY --from=preview /preview/dist ./src/osmfeatures/mcp/preview/dist

# hatch_build.py skips npm when this is set and the HTML is already there.
RUN OSMFEATURES_PREVIEW_DIST=1 pip install --no-cache-dir ".[mcp]"

EXPOSE 8081

CMD ["osmfeatures", "mcp", "--http", "--host", "0.0.0.0", "--port", "8081"]
