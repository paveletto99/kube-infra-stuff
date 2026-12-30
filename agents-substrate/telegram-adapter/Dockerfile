FROM rust:1.100-slim-bookworm AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY src src
RUN cargo build --locked --release

FROM debian:bookworm-slim
COPY --from=build /src/target/release/telegram-adapter /usr/local/bin/telegram-adapter
USER 65534:65534
ENTRYPOINT ["/usr/local/bin/telegram-adapter"]
