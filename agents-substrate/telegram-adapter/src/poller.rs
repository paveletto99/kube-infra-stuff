use std::{env, time::Duration};

use reqwest::{Client, Url, redirect::Policy};
use serde::{Deserialize, Serialize};
use teloxide_core::{
    Bot, RequestError,
    payloads::GetUpdatesSetters,
    requests::Requester,
    types::{AllowedUpdate, ChatId, Update, UpdateKind, UserId},
};

#[derive(Serialize)]
#[serde(tag = "action", rename_all = "snake_case")]
enum Operation<'a> {
    Cursor,
    Ignore,
    Help,
    Bots,
    Status { task_id: &'a str },
    Tell { task_id: &'a str, prompt: &'a str },
    Ack { message_id: i32 },
}

#[derive(Serialize)]
struct TelegramRequest<'a> {
    bot_id: UserId,
    #[serde(skip_serializing_if = "Option::is_none")]
    update_id: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    chat_id: Option<ChatId>,
    #[serde(flatten)]
    operation: Operation<'a>,
}

#[derive(Deserialize)]
struct Cursor {
    next_offset: i32,
    pending: Option<PendingReply>,
}

#[derive(Deserialize)]
struct PendingReply {
    update_id: u32,
    chat_id: ChatId,
    reply: String,
}

struct Poller {
    bot: Bot,
    bot_id: UserId,
    operator: UserId,
    chat: ChatId,
    client: Client,
    endpoint: Url,
    credential: String,
}

fn parse_command(text: &str) -> Operation<'_> {
    let text = text.trim();
    if text == "/bots" {
        return Operation::Bots;
    }
    let Some((command, args)) = text.split_once(char::is_whitespace) else {
        return Operation::Help;
    };
    let args = args.trim();
    let (task_id, rest) = args.split_once(char::is_whitespace).unwrap_or((args, ""));
    let Some(digits) = task_id.strip_prefix("T-") else {
        return Operation::Help;
    };
    if !(3..=16).contains(&digits.len()) || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return Operation::Help;
    }
    let prompt = rest.trim();
    match command {
        "/status" if prompt.is_empty() => Operation::Status { task_id },
        "/tell" if !prompt.is_empty() && prompt.chars().count() <= 4096 => {
            Operation::Tell { task_id, prompt }
        }
        _ => Operation::Help,
    }
}

fn operator_message(update: &Update, operator: UserId, chat: ChatId) -> Operation<'_> {
    let UpdateKind::Message(message) = &update.kind else {
        return Operation::Ignore;
    };
    if message.chat.id != chat
        || !message.chat.is_private()
        || !message
            .from
            .as_ref()
            .is_some_and(|user| user.id == operator && !user.is_bot)
        || message.sender_chat.is_some()
        || message.forward_origin().is_some()
        || message.via_bot.is_some()
    {
        return Operation::Ignore;
    }
    message.text().map(parse_command).unwrap_or(Operation::Help)
}

// Never format a transport error: Telegram embeds the bot token in request URLs.
enum DeliveryError {
    Orchestrator,
    Telegram,
    RateLimited(Duration),
    UnexpectedChat,
}

impl From<RequestError> for DeliveryError {
    fn from(error: RequestError) -> Self {
        match error {
            RequestError::RetryAfter(seconds) => Self::RateLimited(seconds.duration()),
            _ => Self::Telegram,
        }
    }
}

impl Poller {
    async fn request(
        &self,
        operation: Operation<'_>,
        update_id: Option<u32>,
    ) -> Result<Cursor, DeliveryError> {
        let chat_id = match operation {
            Operation::Cursor | Operation::Ignore => None,
            _ => Some(self.chat),
        };
        let request = TelegramRequest {
            bot_id: self.bot_id,
            update_id,
            chat_id,
            operation,
        };
        let result = self
            .client
            .post(self.endpoint.clone())
            .bearer_auth(&self.credential)
            .timeout(Duration::from_secs(10))
            .json(&request)
            .send()
            .await
            .map_err(|_| DeliveryError::Orchestrator)?;
        if !result.status().is_success() || result.content_length().is_none_or(|len| len > 32768) {
            return Err(DeliveryError::Orchestrator);
        }
        let cursor: Cursor = result
            .json()
            .await
            .map_err(|_| DeliveryError::Orchestrator)?;
        if cursor.next_offset < 0 {
            return Err(DeliveryError::Orchestrator);
        }
        Ok(cursor)
    }

    async fn poll_once(&self) -> Result<(), DeliveryError> {
        // A higher getUpdates offset confirms all earlier updates. Only SQLite chooses it.
        let mut cursor = self.request(Operation::Cursor, None).await?;
        if cursor.pending.is_none() {
            let updates = self
                .bot
                .get_updates()
                .offset(cursor.next_offset)
                .limit(1)
                .timeout(25)
                .allowed_updates([AllowedUpdate::Message])
                .await?;
            let Some(update) = updates.first() else {
                return Ok(());
            };
            let operation = operator_message(update, self.operator, self.chat);
            cursor = self.request(operation, Some(update.id.0)).await?;
        }
        if let Some(pending) = cursor.pending {
            if pending.chat_id != self.chat {
                return Err(DeliveryError::UnexpectedChat);
            }
            let sent = self.bot.send_message(self.chat, pending.reply).await?;
            if sent.chat.id != self.chat || !sent.chat.is_private() || sent.id.0 <= 0 {
                return Err(DeliveryError::UnexpectedChat);
            }
            self.request(
                Operation::Ack {
                    message_id: sent.id.0,
                },
                Some(pending.update_id),
            )
            .await?;
        }
        Ok(())
    }
}

fn required(name: &'static str) -> Result<String, &'static str> {
    env::var(name)
        .ok()
        .filter(|v| !v.trim().is_empty())
        .ok_or(name)
}

fn private_id(name: &'static str) -> Result<u64, &'static str> {
    required(name)?
        .parse()
        .ok()
        .filter(|id| (1..1 << 52).contains(id))
        .ok_or(name)
}

/// Run one serial long poller. A configured webhook belongs to another consumer.
pub async fn run() -> Result<(), &'static str> {
    let operator = UserId(private_id("TELEGRAM_USER_ID")?);
    let chat =
        ChatId(i64::try_from(private_id("TELEGRAM_CHAT_ID")?).map_err(|_| "TELEGRAM_CHAT_ID")?);
    let credential = required("TELEGRAM_ADAPTER_CREDENTIAL")?;
    let endpoint = Url::parse(&required("ORCHESTRATOR_URL")?)
        .and_then(|base| base.join("/api/telegram"))
        .map_err(|_| "invalid ORCHESTRATOR_URL")?;
    let client = Client::builder()
        .no_proxy()
        .redirect(Policy::none())
        .connect_timeout(Duration::from_secs(5))
        .timeout(Duration::from_secs(40))
        .build()
        .map_err(|_| "HTTP client setup failed")?;
    let bot = Bot::with_client(required("TELEGRAM_BOT_TOKEN")?, client.clone());
    // A test invocation must never fall back to the real Bot API, even in release builds.
    let bot = if let Ok(url) = env::var("TELEGRAM_TEST_API_URL") {
        if !cfg!(debug_assertions) {
            return Err("fake endpoint requires a debug build");
        }
        let url = Url::parse(&url).map_err(|_| "invalid fake endpoint")?;
        if url.host_str() != Some("127.0.0.1") || url.scheme() != "http" {
            return Err("fake endpoint must be loopback");
        }
        bot.set_api_url(url)
    } else {
        bot
    };
    let webhook = bot
        .get_webhook_info()
        .await
        .map_err(|_| "webhook check failed")?;
    if webhook.url.is_some() {
        return Err("webhook registered; refusing to start polling");
    }
    let bot_id = bot
        .get_me()
        .await
        .map_err(|_| "bot identity check failed")?
        .id;
    let poller = Poller {
        bot,
        bot_id,
        operator,
        chat,
        client,
        endpoint,
        credential,
    };
    let mut backoff = 1;
    loop {
        match poller.poll_once().await {
            Ok(()) => backoff = 1,
            Err(error) => {
                let mut delay = Duration::from_secs(backoff);
                match error {
                    DeliveryError::Telegram => eprintln!("Telegram request failed; retrying"),
                    DeliveryError::Orchestrator => {
                        eprintln!("orchestrator request failed; retrying")
                    }
                    DeliveryError::RateLimited(wait) => delay = delay.max(wait),
                    DeliveryError::UnexpectedChat => {
                        return Err("reply chat mismatch; check operator configuration");
                    }
                }
                tokio::time::sleep(delay).await;
                backoff = (backoff * 2).min(60);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn commands_require_an_explicit_task_and_preserve_the_instruction() {
        assert!(matches!(parse_command("/bots"), Operation::Bots));
        assert!(matches!(
            parse_command("/status T-1000"),
            Operation::Status { task_id: "T-1000" }
        ));
        assert!(matches!(
            parse_command("/tell  T-004  First line\nSecond line"),
            Operation::Tell {
                task_id: "T-004",
                prompt: "First line\nSecond line"
            }
        ));
        for text in [
            "/bots extra",
            "/status T-004 T-005",
            "/tell T-004",
            "/tell coder-01 text",
            "/tell T-4 text",
            "/stop T-004",
            "/new coder-01",
            "plain text",
            "/tell@other T-004 hi",
        ] {
            assert!(matches!(parse_command(text), Operation::Help), "{text}");
        }
    }
}
