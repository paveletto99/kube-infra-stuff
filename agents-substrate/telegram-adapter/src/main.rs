//! Single-consumer Telegram command delivery for the OpenCode lab.
mod poller;

#[tokio::main(flavor = "current_thread")]
async fn main() -> std::process::ExitCode {
    match poller::run().await {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(message) => {
            eprintln!("telegram-adapter: {message}");
            std::process::ExitCode::FAILURE
        }
    }
}
