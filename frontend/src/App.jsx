import { useCallback, useEffect, useState } from "react";

const API_BASE_URL = (import.meta.env.VITE_API_URL || "").replace(/\/+$/, "");

function apiUrl(path) {
  return `${API_BASE_URL}${path}`;
}

async function request(path, options) {
  const response = await fetch(apiUrl(path), options);
  if (!response.ok) {
    let message = `Request failed (${response.status})`;
    try {
      const body = await response.json();
      if (typeof body.detail === "string") message = body.detail;
    } catch {
      // Keep the HTTP status message when the server does not return JSON.
    }
    throw new Error(message);
  }
  return response.json();
}

function StatusPill({ status }) {
  const labels = {
    VERIFIED_F2P: "Fix verified",
    PATCH_FAILED: "Verification failed",
    NO_BUGS: "No bugs found",
    ERROR: "Verification unavailable",
  };
  return (
    <span className={`status-pill status-${(status || "new").toLowerCase()}`}>
      <span className="status-dot" />
      {labels[status] || "Not reviewed"}
    </span>
  );
}

function ConnectionIndicator({ state }) {
  const connected = state === "online";
  return (
    <span className={`connection-indicator ${connected ? "online" : ""}`}>
      <span className="connection-dot" />
      {connected ? "API connected" : state === "checking" ? "Connecting…" : "API offline"}
    </span>
  );
}

function formatDate(value) {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? value
    : new Intl.DateTimeFormat(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(date);
}

function App() {
  const [apiState, setApiState] = useState("checking");
  const [repoInput, setRepoInput] = useState("");
  const [repository, setRepository] = useState(null);
  const [pullRequests, setPullRequests] = useState([]);
  const [selectedPr, setSelectedPr] = useState(null);
  const [analysis, setAnalysis] = useState(null);
  const [loadingRepo, setLoadingRepo] = useState(false);
  const [analyzingId, setAnalyzingId] = useState(null);
  const [loadingAnalysisId, setLoadingAnalysisId] = useState(null);
  const [applyingId, setApplyingId] = useState(null);
  const [mergingId, setMergingId] = useState(null);
  const [error, setError] = useState("");

  const checkHealth = useCallback(async () => {
    setApiState("checking");
    try {
      const result = await request("/api/health");
      setApiState(result.status === "ok" ? "online" : "offline");
    } catch {
      setApiState("offline");
    }
  }, []);

  useEffect(() => {
    checkHealth();
  }, [checkHealth]);

  async function connectRepository(event) {
    event.preventDefault();
    setError("");
    setLoadingRepo(true);
    setAnalysis(null);
    setSelectedPr(null);
    try {
      const result = await request("/api/repos/connect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repo_url: repoInput.trim() }),
      });
      setRepository(result);
      setPullRequests(result.pull_requests);
      setRepoInput(result.full_name);
      if (result.pull_requests.length === 0) {
        setSelectedPr(null);
      }
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setLoadingRepo(false);
    }
  }

  async function selectPullRequest(pullRequest) {
    setSelectedPr(pullRequest);
    setAnalysis(null);
    setError("");
    if (!pullRequest.latest_analysis_id) return;

    setLoadingAnalysisId(pullRequest.id);
    try {
      const result = await request(`/api/prs/${pullRequest.id}/analysis`);
      setAnalysis(result);
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setLoadingAnalysisId(null);
    }
  }

  async function analyzePullRequest(pullRequest, force = false) {
    setSelectedPr(pullRequest);
    setError("");
    setAnalyzingId(pullRequest.id);
    setAnalysis(null);
    try {
      const result = await request(
        `/api/prs/${pullRequest.id}/analyze${force ? "?force=true" : ""}`,
        { method: "POST" },
      );
      setAnalysis(result);
      setPullRequests((current) =>
        current.map((item) =>
          item.id === pullRequest.id
            ? {
                ...item,
                latest_analysis_id: result.analysis_id,
                latest_status: result.verification_status,
                workflow_stage: result.workflow_stage,
              }
            : item,
        ),
      );
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setAnalyzingId(null);
    }
  }

  async function applyFix(pullRequest) {
    setError("");
    setApplyingId(pullRequest.id);
    try {
      const result = await request(`/api/prs/${pullRequest.id}/apply-fix`, {
        method: "POST",
      });
      setAnalysis(result);
      setPullRequests((current) =>
        current.map((item) =>
          item.id === pullRequest.id
            ? {
                ...item,
                latest_analysis_id: result.analysis_id,
                latest_status: result.verification_status,
                workflow_stage: result.workflow_stage,
                head_sha: result.head_sha,
              }
            : item,
        ),
      );
      setSelectedPr((current) =>
        current?.id === pullRequest.id
          ? {
              ...current,
              latest_analysis_id: result.analysis_id,
              latest_status: result.verification_status,
              workflow_stage: result.workflow_stage,
              head_sha: result.head_sha,
            }
          : current,
      );
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setApplyingId(null);
    }
  }

  async function mergePullRequest(pullRequest) {
    if (!window.confirm(`Approve and merge PR #${pullRequest.pr_number}?`)) {
      return;
    }
    setError("");
    setMergingId(pullRequest.id);
    try {
      await request(`/api/prs/${pullRequest.id}/merge`, { method: "POST" });
      setPullRequests((current) =>
        current.map((item) =>
          item.id === pullRequest.id
            ? { ...item, state: "MERGED", workflow_stage: "MERGED" }
            : item,
        ),
      );
      setSelectedPr((current) =>
        current?.id === pullRequest.id
          ? { ...current, state: "MERGED", workflow_stage: "MERGED" }
          : current,
      );
      setAnalysis((current) =>
        current
          ? { ...current, workflow_stage: "MERGED" }
          : current,
      );
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setMergingId(null);
    }
  }

  const totalReviewed = pullRequests.filter((item) => item.latest_status).length;
  const findings = analysis?.bugs || [];
  const remainingCriticalHigh =
    analysis?.reanalysis?.bugs?.filter((bug) =>
      ["critical", "high"].includes(bug.severity),
    ).length || 0;

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <a className="brand" href="#" aria-label="RepoSentry home">
          <span className="brand-mark" aria-hidden="true">
            <svg viewBox="0 0 32 32" fill="none">
              <path d="M16 3.5 27 8v7.3c0 6.7-4.5 11.1-11 13.2C9.5 26.4 5 22 5 15.3V8l11-4.5Z" />
              <path d="m11.5 15.7 3 3.1 6.4-6.7" />
            </svg>
          </span>
          <span className="brand-name">repo<span>sentry</span></span>
        </a>

        <div className="sidebar-section-label">WORKSPACE</div>
        <div className="workspace-card">
          <span className="workspace-icon">⌘</span>
          <span className="workspace-copy">
            <strong>Code review</strong>
            <small>Pull request monitor</small>
          </span>
          <span className="workspace-chevron">⌄</span>
        </div>

        <div className="sidebar-section-label repo-label">REPOSITORY</div>
        {repository ? (
          <div className="repo-context">
            <span className="repo-context-icon">GH</span>
            <span className="repo-context-name">{repository.full_name}</span>
          </div>
        ) : (
          <p className="sidebar-hint">Connect a GitHub repository to get started.</p>
        )}

        <div className="sidebar-spacer" />
        <div className="sidebar-note">
          <span className="note-icon">✦</span>
          <p>Every change deserves a second look.</p>
          <span className="note-caption">AI-assisted review · Human-controlled fixes</span>
        </div>
        <div className="sidebar-footer">
          <span className="avatar">RS</span>
          <span><strong>RepoSentry</strong><small>Local workspace</small></span>
          <span className="footer-menu">···</span>
        </div>
      </aside>

      <main className="main-content">
        <header className="topbar">
          <div className="breadcrumb">
            <span>Workspace</span><span className="breadcrumb-slash">/</span>
            <strong>Pull requests</strong>
          </div>
          <div className="topbar-actions">
            <ConnectionIndicator state={apiState} />
            <button className="icon-button" onClick={checkHealth} title="Check API connection" aria-label="Check API connection">
              <svg viewBox="0 0 20 20" fill="none"><path d="M16.2 9a6.3 6.3 0 0 0-11.7-2L3 9m0 0V5.8M3 9h3.2M3.8 11a6.3 6.3 0 0 0 11.7 2l1.5-2m0 0v3.2m0-3.2h-3.2" /></svg>
            </button>
            <span className="topbar-avatar">G</span>
          </div>
        </header>

        <div className="page-content">
          <section className="page-heading">
            <div>
              <div className="eyebrow"><span className="eyebrow-line" /> REVIEW CENTER</div>
              <h1>Pull request review</h1>
              <p className="page-description">Find issues early. Ship with confidence.</p>
            </div>
            <form className="connect-form" onSubmit={connectRepository}>
              <label className="sr-only" htmlFor="repository-url">GitHub repository URL</label>
              <span className="input-github" aria-hidden="true">GH</span>
              <input
                id="repository-url"
                value={repoInput}
                onChange={(event) => setRepoInput(event.target.value)}
                placeholder="owner/repository or GitHub URL"
                required
              />
              <button type="submit" disabled={loadingRepo || apiState !== "online"}>
                {loadingRepo ? <><span className="spinner" /> Connecting</> : <><span>＋</span> Connect repo</>}
              </button>
            </form>
          </section>

          {error && (
            <div className="error-banner" role="alert">
              <span className="error-icon">!</span>
              <span>{error}</span>
              <button onClick={() => setError("")} aria-label="Dismiss error">×</button>
            </div>
          )}

          <section className="stats-grid" aria-label="Repository overview">
            <article className="stat-card">
              <span className="stat-icon stat-icon-purple">⇄</span>
              <span className="stat-label">OPEN PULL REQUESTS</span>
              <strong className="stat-value">{pullRequests.length}</strong>
              <span className="stat-caption">{repository ? `in ${repository.full_name}` : "Connect a repository to begin"}</span>
            </article>
            <article className="stat-card">
              <span className="stat-icon stat-icon-green">✓</span>
              <span className="stat-label">REVIEWS COMPLETED</span>
              <strong className="stat-value">{totalReviewed}<span className="stat-total"> / {pullRequests.length}</span></strong>
              <span className="stat-caption">Pull requests analyzed</span>
            </article>
            <article className="stat-card">
              <span className="stat-icon stat-icon-amber">⌕</span>
              <span className="stat-label">NEEDS ATTENTION</span>
              <strong className="stat-value">{pullRequests.filter((item) => item.latest_status === "PATCH_FAILED").length}</strong>
              <span className="stat-caption">Reviews with unverified fixes</span>
            </article>
            <article className="stat-card stat-card-health">
              <span className="stat-icon stat-icon-blue">⌁</span>
              <span className="stat-label">BACKEND STATUS</span>
              <strong className={`health-value ${apiState}`}>{apiState === "online" ? "Operational" : apiState === "checking" ? "Checking" : "Unavailable"}</strong>
              <span className="stat-caption">RepoSentry API</span>
            </article>
          </section>

          <section className="content-grid">
            <div className="panel pull-requests-panel">
              <div className="panel-heading">
                <div>
                  <h2>Open pull requests</h2>
                  <p>{repository ? `Review changes in ${repository.full_name}` : "Connect a repository to see incoming changes"}</p>
                </div>
                <span className="count-badge">{pullRequests.length}</span>
              </div>
              {!repository ? (
                <div className="empty-state">
                  <span className="empty-illustration">
                    <svg viewBox="0 0 64 64" fill="none" aria-hidden="true">
                      <rect x="10" y="12" width="44" height="40" rx="8" />
                      <path d="M22 25h20M22 33h12M22 41h17" />
                      <circle cx="47" cy="45" r="9" />
                      <path d="m44 45 2 2 4-4" />
                    </svg>
                  </span>
                  <h3>Your review queue starts here</h3>
                  <p>Connect a GitHub repository above. RepoSentry will fetch its open pull requests for review.</p>
                </div>
              ) : pullRequests.length === 0 ? (
                <div className="empty-state compact-empty">
                  <span className="empty-symbol">✓</span>
                  <h3>All clear</h3>
                  <p>No open pull requests found in this repository.</p>
                </div>
              ) : (
                <div className="pr-list">
                  {pullRequests.map((pullRequest) => (
                    <article
                      className={`pr-row ${selectedPr?.id === pullRequest.id ? "selected" : ""}`}
                      key={pullRequest.id}
                    >
                      <button className="pr-main" onClick={() => selectPullRequest(pullRequest)}>
                        <span className={`pr-icon ${pullRequest.state === "open" ? "pr-open" : ""}`}>⇄</span>
                        <span className="pr-info">
                          <span className="pr-title">{pullRequest.title}</span>
                          <span className="pr-meta"><span>#{pullRequest.pr_number}</span><span className="meta-dot">·</span><span>{pullRequest.author ? `by ${pullRequest.author}` : "Unknown author"}</span></span>
                        </span>
                      </button>
                      <div className="pr-actions">
                        {pullRequest.state === "MERGED" ? (
                          <span className="status-pill status-merged">
                            <span className="status-dot" />
                            Merged
                          </span>
                        ) : (
                          <StatusPill status={pullRequest.latest_status} />
                        )}
                        <button
                          className={`review-button ${pullRequest.latest_status ? "review-again" : ""}`}
                          onClick={() => analyzePullRequest(pullRequest, Boolean(pullRequest.latest_status))}
                          disabled={
                            analyzingId === pullRequest.id ||
                            applyingId === pullRequest.id ||
                            mergingId === pullRequest.id ||
                            apiState !== "online"
                          }
                        >
                          {analyzingId === pullRequest.id ? <><span className="spinner" /> Reviewing</> : pullRequest.latest_status ? "Re-review" : "Review"}
                        </button>
                      </div>
                    </article>
                  ))}
                </div>
              )}
              {repository && pullRequests.length > 0 && (
                <div className="list-footer">
                  <span>Showing {pullRequests.length} open {pullRequests.length === 1 ? "pull request" : "pull requests"}</span>
                  <span>Default branch: <strong>{repository.default_branch || "not specified"}</strong></span>
                </div>
              )}
            </div>

            <aside className="panel analysis-panel">
              <div className="panel-heading analysis-heading">
                <div>
                  <div className="analysis-title-row"><span className="analysis-spark">✦</span><h2>Review details</h2></div>
                  <p>{selectedPr ? `#${selectedPr.pr_number} · ${selectedPr.title}` : "Select a pull request to inspect"}</p>
                </div>
              </div>
              {!selectedPr ? (
                <div className="details-placeholder">
                  <span className="placeholder-icon">⌕</span>
                  <p>Select a pull request to view its review summary, findings, and verification result.</p>
                </div>
              ) : loadingAnalysisId === selectedPr.id || analyzingId === selectedPr.id || applyingId === selectedPr.id || mergingId === selectedPr.id ? (
                <div className="analysis-loading">
                  <span className="large-spinner" />
                  <strong>
                    {applyingId === selectedPr.id
                      ? "Applying fix & re-analyzing"
                      : mergingId === selectedPr.id
                        ? "Merging pull request"
                        : analyzingId === selectedPr.id
                          ? "Review in progress"
                          : "Loading review"}
                  </strong>
                  <p>
                    {applyingId === selectedPr.id
                      ? "Pushing the verified patch, posting its explanation, and checking the updated changes."
                      : mergingId === selectedPr.id
                        ? "Confirming the GitHub merge and updating this review."
                        : analyzingId === selectedPr.id
                          ? "Fetching changes, checking for bugs, and verifying any proposed fix."
                          : "Retrieving the latest saved analysis."}
                  </p>
                </div>
              ) : analysis ? (
                <div className="analysis-results">
                  <div className="result-status">
                    <StatusPill status={analysis.verification_status} />
                    <time>{formatDate(analysis.created_at)}</time>
                  </div>
                  <div className="summary-block">
                    <h3>Summary</h3>
                    <p>{analysis.summary}</p>
                  </div>
                  <div className="findings-heading">
                    <h3>Findings</h3>
                    <span>{findings.length}</span>
                  </div>
                  {findings.length > 0 ? (
                    <div className="finding-list">
                      {findings.map((finding, index) => (
                        <article className="finding-card" key={`${finding.file_path}-${finding.line_start}-${index}`}>
                          <div className="finding-topline">
                            <span className={`severity severity-${finding.severity}`}>{finding.severity}</span>
                            <span className="finding-location">{finding.file_path}:{finding.line_start}{finding.line_end !== finding.line_start ? `–${finding.line_end}` : ""}</span>
                          </div>
                          <h4>{finding.title}</h4>
                          <p>{finding.description}</p>
                          {finding.evidence && <pre className="evidence">{finding.evidence}</pre>}
                        </article>
                      ))}
                    </div>
                  ) : (
                    <div className="no-findings"><span>✓</span><div><strong>No actionable bugs found</strong><p>The reviewed changes look good.</p></div></div>
                  )}
                  {analysis.verification_logs && (
                    <details className="verification-details">
                      <summary>Verification output</summary>
                      <pre>{analysis.verification_logs}</pre>
                    </details>
                  )}
                  {analysis.patch_diff && (
                    <a className="download-patch" href={apiUrl(`/api/analysis/${analysis.analysis_id}/patch`)}>
                      <span>↓</span>
                      {analysis.verification_status === "VERIFIED_F2P"
                        ? "Download verified patch"
                        : "Download unverified patch"}
                    </a>
                  )}
                  {analysis.regression_tests && (
                    <details className="verification-details">
                      <summary>Generated regression tests</summary>
                      <pre>{analysis.regression_tests}</pre>
                    </details>
                  )}
                  {analysis.verification_status === "VERIFIED_F2P" &&
                    analysis.workflow_stage === "AUDITED" && (
                      <div className="workflow-actions">
                        <p>The verified patch is ready for your review before it is applied to the PR branch.</p>
                        <button
                          className="workflow-button"
                          onClick={() => applyFix(selectedPr)}
                          disabled={apiState !== "online"}
                        >
                          Apply Fix &amp; Re-Analyze
                        </button>
                      </div>
                    )}
                  {["RE_ANALYZED", "MERGED"].includes(analysis.workflow_stage) && (
                    <>
                      {analysis.explanation && (
                        <section className="explanation-card">
                          <h3>What Changed</h3>
                          <h4>Root cause</h4>
                          <p>{analysis.explanation.root_cause}</p>
                          <h4>Changes made</h4>
                          <ul>
                            {analysis.explanation.changes_made.map((change, index) => (
                              <li key={`${index}-${change}`}>{change}</li>
                            ))}
                          </ul>
                          <h4>Verification</h4>
                          <p>{analysis.explanation.verification_summary}</p>
                          <small>{analysis.explanation.merge_readiness_note}</small>
                        </section>
                      )}
                      <div
                        className={`reanalysis-banner ${remainingCriticalHigh ? "has-findings" : ""}`}
                        role="status"
                      >
                        <strong>
                          {remainingCriticalHigh === 0
                            ? "0 Critical/High Bugs Remaining"
                            : `${remainingCriticalHigh} Critical/High Bugs Remaining`}
                        </strong>
                        <p>{analysis.reanalysis?.summary}</p>
                      </div>
                      {analysis.workflow_stage === "RE_ANALYZED" &&
                        remainingCriticalHigh === 0 &&
                        selectedPr.state !== "MERGED" && (
                          <button
                            className="workflow-button merge-button"
                            onClick={() => mergePullRequest(selectedPr)}
                            disabled={apiState !== "online"}
                          >
                            Approve &amp; Merge PR
                          </button>
                        )}
                    </>
                  )}
                  {analysis.workflow_stage === "MERGED" && (
                    <div className="merged-card" role="status">
                      <span className="status-dot" />
                      Pull request merged
                    </div>
                  )}
                  <button className="rerun-link" onClick={() => analyzePullRequest(selectedPr, true)} disabled={apiState !== "online"}>
                    Run a fresh review
                  </button>
                </div>
              ) : (
                <div className="details-empty">
                  <span className="empty-symbol">✦</span>
                  <h3>Ready for review</h3>
                  <p>Start an analysis to see the summary, findings, and verified patch here.</p>
                  <button className="primary-button" onClick={() => analyzePullRequest(selectedPr)} disabled={apiState !== "online"}>
                    Start review <span>→</span>
                  </button>
                </div>
              )}
            </aside>
          </section>
          <footer className="page-footer">
            <span><span className="footer-check">✓</span> Built for safer, more confident code reviews</span>
            <span>RepoSentry <span className="footer-separator">·</span> Local development</span>
          </footer>
        </div>
      </main>
    </div>
  );
}

export default App;
