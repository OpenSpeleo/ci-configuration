use clap::{Args, Parser, Subcommand};

#[derive(Parser)]
#[command(version, about = "Manage this account's OpenSpeleo worker slots")]
pub struct Cli {
    #[command(subcommand)]
    pub command: Action,
}

#[derive(Args)]
pub struct Interrupt {
    /// Terminate active runners and their child processes.
    #[arg(long)]
    pub force: bool,
}

#[derive(Subcommand)]
pub enum Action {
    /// Enroll this host and provision its worker services.
    Install,
    /// Start stopped slots and leave running slots alone.
    Start,
    /// Show local service and lease state for every slot.
    Status,
    /// Stop slots when idle.
    Stop(Interrupt),
    /// Install the worker revision served by the scheduler.
    Update(Interrupt),
    /// Remove services, local worker data and the scheduler registration.
    Uninstall,
    #[command(hide = true)]
    RunSlot { slot: u32 },
    #[command(hide = true)]
    CleanWorkspace,
    #[command(hide = true)]
    ApplyUpdate(Interrupt),
    #[command(hide = true)]
    RemoveInstallation,
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn force_is_scoped_to_stop_and_update() {
        for action in ["stop", "update"] {
            assert!(Cli::try_parse_from(["worker", action, "--force"]).is_ok());
        }
        for action in ["install", "start", "status", "uninstall", "shutdown"] {
            assert!(Cli::try_parse_from(["worker", action, "--force"]).is_err());
        }
    }
}
