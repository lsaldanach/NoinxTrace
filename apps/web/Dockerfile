# Multi-architecture index digest. Dependabot proposes updates.
FROM node:26.15.0-bookworm-slim@sha256:4a5807762790d6e489c993634938788d597859e636be4c5219f4f3690119ba2f AS node-base
ENV NEXT_TELEMETRY_DISABLED=1
WORKDIR /app

FROM node-base AS deps
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts
COPY . .

FROM deps AS test
RUN npm run build && npm test

FROM deps AS build
ARG NOINXTRACE_API_ORIGIN
ENV NOINXTRACE_API_ORIGIN=$NOINXTRACE_API_ORIGIN NOINXTRACE_STANDALONE=1
RUN mkdir -p public && npm run build

FROM node-base AS runtime
ENV NODE_ENV=production HOSTNAME=0.0.0.0 PORT=3000
COPY --from=build /app/.next/standalone ./
COPY --from=build /app/.next/static ./.next/static
COPY --from=build /app/public ./public
USER node
CMD ["node", "server.js"]
