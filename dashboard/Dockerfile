# syntax=docker/dockerfile:1
#
# The dashboard as a static site behind nginx. Used by ../compose.yaml; on its
# own it serves the synthetic sample bundled at build time:
#
#   docker build -t health-dashboard dashboard/
#   docker run --rm -p 127.0.0.1:8080:8080 health-dashboard

# ---- build: same toolchain as CI (glibc Node 22, npm ci from the lockfile)
FROM node:22-bookworm-slim AS build
WORKDIR /app
COPY package.json package-lock.json .npmrc ./
RUN npm ci --no-audit --no-fund
COPY . .
RUN npm run build

# ---- runtime: nginx as a non-root user, listening on 8080
FROM nginxinc/nginx-unprivileged:1.27-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 8080
HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=5 \
    CMD wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1
