# Build context: the repository root (npm workspaces). See docker-compose.yml.
FROM node:22.23.5-alpine@sha256:f4081a5ddded4f76ddd2ae8cc37b3d817926871c64b11b8f684be2a588a7792d AS deps
WORKDIR /repo
COPY package.json package-lock.json ./
COPY packages/shared/package.json packages/shared/
COPY apps/admin-web/package.json apps/admin-web/
COPY apps/web/package.json apps/web/
# Cache mount: packages fetched before a failed/slow build survive, so a rerun resumes.
RUN --mount=type=cache,target=/root/.npm \
    npm ci --prefer-offline --fetch-timeout=600000 --fetch-retries=5 --fetch-retry-maxtimeout=120000  # exactly package-lock.json (run `make lock` if it's missing)

FROM deps AS build
COPY packages/shared packages/shared
COPY apps/admin-web apps/admin-web
ENV NEXT_TELEMETRY_DISABLED=1
RUN npm run build -w apps/admin-web

FROM node:22.23.5-alpine@sha256:f4081a5ddded4f76ddd2ae8cc37b3d817926871c64b11b8f684be2a588a7792d AS run
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 PORT=3000 HOSTNAME=0.0.0.0
RUN addgroup -S app && adduser -S app -G app
COPY --from=build --chown=app:app /repo/apps/admin-web/.next/standalone ./
COPY --from=build --chown=app:app /repo/apps/admin-web/.next/static ./apps/admin-web/.next/static
USER app
EXPOSE 3000
CMD ["node", "apps/admin-web/server.js"]
