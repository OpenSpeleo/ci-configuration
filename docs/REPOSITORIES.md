# Repository access and native placement

The GitHub App installation identifies the organization. Its scheduler-owned
runner group grants selected private repositories access to two scale sets,
`ospl-macos-arm64` and `ospl-windows-x64`. Both listeners start automatically.
All enabled repositories share the physical slots for each platform. GitHub
assigns the job and records the runner name and group ID.

## Upgrade the NAS scheduler

Use the same Compose project and named state volume. The volume holds the App
keys, worker CA, browser sessions, enrolled machines, reservations and job
history. Updating repository placement requires only the scheduler image.

1. Open **Manage repository access** and verify each consuming repository has
   **GitHub access confirmed**. If an existing installation needs a permissions
   update, use **App permissions** to request organization **Self-hosted
   runners** read and write, and repository **Actions** and **Metadata** read.
   An organization owner approves the request via **Installation approval**. An
   operator starting a fresh installation selects the organization and adds each
   repository explicitly.
2. When replacing a scheduler that used repository-scoped pools, first record
   the source repository, group and scale-set IDs and take a private backup of
   the state volume. In the dashboard, record queued and acquired requests,
   assigned runner names, job links, worker revisions and leased slots. Switch
   new product jobs to their hosted fallback or pause new dispatches during the
   cutover. Let running jobs finish their cache and artifact post-actions. For a
   stranded queued run, retain its ref and inputs and check that it has no
   active job or lease before cancelling it. A running sibling in the same
   workflow must finish before cancelling the run.
3. After the reviewed image is published, replace the scheduler from its Compose
   directory and check both organization listeners:

   ```sh
   docker compose up -d --pull always
   docker compose exec scheduler /scheduler ready
   ```

   Open **Manage repository access**. Both pools should show **Connected** and
   the verified organization's group ID. Existing worker services reconnect with
   their enrolled identities. Leave their launchers and slot directories in
   place.

4. If a previous deployment registered a scale set under the same public label
   in a repository, replacing the scheduler stops its listener. The GitHub
   scale-set registration can still exist and a previously queued job can retain
   that destination. Before resuming production in that repository, retire
   unused, conflicting registrations at their original scope. Using an
   administrator's scale-set client scoped to that repository, look up the saved
   set with `GetRunnerScaleSetByID`, verify its group, name and labels against
   the recorded source, and confirm zero demand, no running jobs or registered
   runners and no occupied local slots. Call `DeleteRunnerScaleSet` on that ID
   and confirm the old lookup returns HTTP 404. Keep the organization group and
   its sets intact. If the source has work or its identity cannot be confirmed,
   keep the affected product on hosted runners while investigating.
   [GitHub scale-set client](https://github.com/actions/scaleset/blob/main/client.go)
5. Dispatch a **fresh** trusted qualification run for each platform. Verify its
   GitHub job record against the group ID shown on the dashboard and match the
   runner name to a host and slot. Re-dispatch any stranded work from its
   recorded ref and inputs, observing each product's release approval rules.
   Restore each product's native routing once its qualification passes.

## Verify placement and repository access

A heartbeat shows the worker can reach the NAS. **Connected** means the pool has
opened a GitHub listener session. Free slots also require successful cleanup and
sufficient disk space. Only a GitHub job with an assigned runner name and the
intended group ID confirms placement. To record them, use the job ID from its
Actions link:

```sh
gh api "repos/$repo/actions/jobs/$job_id" \
  --jq '{html_url,runner_name,runner_group_id,runner_group_name,conclusion}'
```

For **Connecting**, open **Manage repository access** and read the listener
error for that pool. Check the installation approval, selected-repository group
policy, registered pool labels and any reported GitHub retry interval. A failed
inventory refresh retains the last verified selection and its verification time.

Before routing a second repository's production jobs, add it in the dashboard
and confirm the first repository still has access. Run both platforms, overlap
work from both repositories, and verify recursive checkout, remote cache traffic
and artifact delivery to a hosted consumer. Record job links and artifact IDs.
Exercise both Windows hosts. Remove the controlled repository from the
confirmation page during a test job and observe the job through its
post-actions. Dispatch a new test job and confirm it waits while the first
repository continues receiving work. Cancel the waiting test and restore access.

Each consuming workflow can revert one platform using its GitHub-hosted
override. Dispatch a fresh run to evaluate its new destination. Other
repositories continue to use their existing group access.

## Onboard the next private repository

1. Grant the fleet App access to the trusted private organization repository.
2. In **Manage repository access**, select it, click **Add repository** and
   check for **GitHub access confirmed**.
3. Set its trusted native jobs' `runs-on` destinations to `ospl-macos-arm64` and
   `ospl-windows-x64`, keeping a per-platform hosted fallback.
4. Verify one completed job's assigned runner and group on each platform.
