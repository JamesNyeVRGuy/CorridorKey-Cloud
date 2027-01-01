'use client';

import { useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import styles from './page.module.css';
import ConfirmDialog from '@/components/ConfirmDialog';

type GpuVendor = 'nvidia' | 'amd';

interface NodeToken {
	token_preview: string;
	expires_at?: number | null; // set once a rotated token's replacement has been used
	used_after_replacement_at?: number | null;
	ip_changed_recently?: boolean;
	last_ip?: string | null; // platform admins only
	label: string;
	org_id: string;
	node_id: string | null;
	revoked: boolean;
	created_at: number;
}

const HF_BASE = 'https://huggingface.co/JamesNyeVRGuy/corridorkey-node/resolve/main/latest';

const STEPS = [
	{ n: 1, label: 'GPU Type' },
	{ n: 2, label: 'Auth Token' },
	{ n: 3, label: 'Docker Compose' },
	{ n: 4, label: 'Run' },
];

const WATCHTOWER = `
  # Auto-updater — checks for new node images every hour
  watchtower:
    image: nickfedor/watchtower
    restart: unless-stopped
    environment:
      - WATCHTOWER_LABEL_ENABLE=true
      - WATCHTOWER_CLEANUP=true
      - WATCHTOWER_POLL_INTERVAL=3600
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock`;

const NVIDIA_UBUNTU = `curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -s -L https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \\
  | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \\
  | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
sudo apt-get update
sudo apt-get install -y nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker`;

const NVIDIA_ARCH = `sudo pacman -S nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker

# If you still get "unresolvable CDI devices nvidia.com/gpu=all":
sudo mkdir -p /etc/cdi
sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
nvidia-ctk cdi list    # should show nvidia.com/gpu=all
sudo systemctl restart docker`;

const NVIDIA_FEDORA = `curl -s -L https://nvidia.github.io/libnvidia-container/stable/rpm/nvidia-container-toolkit.repo \\
  | sudo tee /etc/yum.repos.d/nvidia-container-toolkit.repo
sudo dnf install -y nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker`;

const AMD_UBUNTU = `sudo apt-get update
sudo apt-get install -y "linux-headers-$(uname -r)" "linux-modules-extra-$(uname -r)"
wget https://repo.radeon.com/amdgpu-install/6.3/ubuntu/jammy/amdgpu-install_6.3.60300-1_all.deb
sudo apt-get install -y ./amdgpu-install_6.3.60300-1_all.deb
sudo amdgpu-install --usecase=dkms,rocm
sudo usermod -aG video,render $USER
# Log out and back in for group membership to apply, then verify:
rocminfo | head`;

const AMD_ARCH = `sudo pacman -S rocm-hip-runtime rocm-hip-libraries rocm-smi-lib
sudo usermod -aG video,render $USER
# Log out and back in, then verify:
rocminfo | head`;

const AMD_FEDORA = `sudo dnf install -y rocm-hip rocm-runtime rocm-smi
sudo usermod -aG video,render $USER
# Log out and back in, then verify:
rocminfo | head`;

async function authFetch(path: string, opts?: RequestInit) {
	const token = localStorage.getItem('ck:auth_token');
	const headers: Record<string, string> = { 'Content-Type': 'application/json' };
	if (token) headers['Authorization'] = `Bearer ${token}`;
	return fetch(path, { ...opts, headers }).then((r) => r.json());
}

function copyToClipboard(text: string) {
	navigator.clipboard.writeText(text);
}

function Cmd({ children }: { children: string }) {
	return <pre className={`${styles.runCmd} mono`}>{children}</pre>;
}

export default function NodeSetupPage() {
	const [step, setStep] = useState(1);
	const [gpuVendor, setGpuVendor] = useState<GpuVendor>('nvidia');
	const [setupInfo, setSetupInfo] = useState<{ main_url: string; image: string } | null>(null);

	// Token generation
	const [userOrgs, setUserOrgs] = useState<{ org_id: string; name: string }[]>([]);
	const [selectedOrgId, setSelectedOrgId] = useState('');
	const [tokenLabel, setTokenLabel] = useState('');
	const [tokenGenerating, setTokenGenerating] = useState(false);
	const [generatedToken, setGeneratedToken] = useState('');
	const [generatedTokenLabel, setGeneratedTokenLabel] = useState('');

	// Existing tokens
	const [nodeTokens, setNodeTokens] = useState<NodeToken[]>([]);
	const [showRevokedTokens, setShowRevokedTokens] = useState(false);
	const [revokingToken, setRevokingToken] = useState<NodeToken | null>(null);

	const nodeImage = setupInfo ? setupInfo.image.replace(/:[\w.-]+$/, `:${gpuVendor}`) : '';

	useEffect(() => {
		(async () => {
			try {
				const [setup, orgsRes, tokensRes] = await Promise.all([
					authFetch('/api/farm/setup'),
					authFetch('/api/orgs'),
					authFetch('/api/farm/tokens'),
				]);
				setSetupInfo(setup);
				const orgs: { org_id: string; name: string }[] = orgsRes?.orgs ?? [];
				setUserOrgs(orgs);
				setNodeTokens(tokensRes?.tokens ?? []);
				if (orgs.length > 0) setSelectedOrgId((cur) => cur || orgs[0].org_id);
			} catch {
				/* ignore */
			}
		})();
	}, []);

	async function generateToken() {
		if (!tokenLabel.trim() || !selectedOrgId) return;
		setTokenGenerating(true);
		setGeneratedToken('');
		try {
			const res = await fetch('/api/farm/tokens', {
				method: 'POST',
				headers: { Authorization: `Bearer ${localStorage.getItem('ck:auth_token')}`, 'Content-Type': 'application/json' },
				body: JSON.stringify({ org_id: selectedOrgId, label: tokenLabel.trim() }),
			});
			const data = await res.json();
			if (res.ok) {
				setGeneratedToken(data.token);
				setGeneratedTokenLabel(tokenLabel.trim());
				setTokenLabel('');
				const tokensRes = await authFetch('/api/farm/tokens');
				setNodeTokens(tokensRes?.tokens ?? []);
				setStep(3);
			}
		} catch {
			/* ignore */
		} finally {
			setTokenGenerating(false);
		}
	}

	async function revokeToken() {
		if (!revokingToken) return;
		const prefix = revokingToken.token_preview.replace(/\.+$/, '');
		const response = await fetch(`/api/farm/tokens/${encodeURIComponent(prefix)}`, {
			method: 'DELETE',
			headers: { Authorization: `Bearer ${localStorage.getItem('ck:auth_token')}` },
		});
		if (!response.ok) throw new Error(`Token revocation failed (${response.status})`);
		setNodeTokens((prev) => prev.map((t) => (t.token_preview === revokingToken.token_preview ? { ...t, revoked: true } : t)));
		setRevokingToken(null);
		// Revoking also revokes the tokens linked to this one by rotation.
		const tokensRes = await authFetch('/api/farm/tokens');
		if (tokensRes?.tokens) setNodeTokens(tokensRes.tokens);
	}

	const composeText = useMemo(() => {
		if (!setupInfo) return '';
		const token = generatedToken || '<paste token here>';
		const name = generatedTokenLabel || 'my-node';
		const common = `    environment:
      - CK_MAIN_URL=${setupInfo.main_url}
      - CK_AUTH_TOKEN=${token}
      - CK_NODE_NAME=${name}
      - CK_NODE_GPUS=auto
    volumes:
      - ck-weights-v2:/app/weights
      - ck-vfms:/app/vfms
      - ck-compile-cache:/app/.cache/corridorkey
      - ck-node-state:/app/.state
${WATCHTOWER}

volumes:
  ck-weights-v2:
  ck-vfms:
  ck-compile-cache:
  ck-node-state:`;
		const head = `services:
  corridorkey-node:
    image: ${nodeImage}
    restart: unless-stopped
    labels:
      - com.centurylinklabs.watchtower.enable=true
`;
		if (gpuVendor === 'nvidia') {
			return `${head}    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: all
              capabilities: [gpu]
${common}`;
		}
		return `${head}    devices:
      - /dev/kfd
      - /dev/dri
    security_opt:
      - seccomp=unconfined
    group_add:
      - video
${common}`;
	}, [setupInfo, generatedToken, generatedTokenLabel, gpuVendor, nodeImage]);

	const orgMap = useMemo(() => Object.fromEntries(userOrgs.map((o) => [o.org_id, o.name])), [userOrgs]);
	const activeTokens = useMemo(
		() =>
			nodeTokens
				.filter((t) => !t.revoked)
				.sort((a, b) => (orgMap[a.org_id] || '').localeCompare(orgMap[b.org_id] || '')),
		[nodeTokens, orgMap],
	);
	const revokedTokens = nodeTokens.filter((t) => t.revoked);

	return (
		<div className={styles.page}>
			<title>Add Node — CorridorKey</title>
			<header className={styles.pageHeader}>
				<Link href="/nodes" className={`${styles.backLink} mono`}>
					&larr; Back to Fleet
				</Link>
				<h1 className={styles.pageTitle}>Add a Node</h1>
				<p className={styles.pageSubtitle}>Connect a GPU to the community render farm</p>
			</header>

			<section id="requirements" className={styles.requirements} aria-labelledby="requirements-title">
				<h2 id="requirements-title" className={styles.stepTitle}>Requirements</h2>
				<ul>
					<li>NVIDIA GPUs with NVIDIA Container Toolkit, AMD GPUs with ROCm on Linux, or the Windows standalone binary.</li>
					<li>Docker with Compose v2 for Linux container installs.</li>
					<li>Outbound HTTPS access to the server URL shown in the compose file.</li>
					<li>Free disk space for model weights.</li>
				</ul>
			</section>

			<div className={styles.steps}>
				{STEPS.map((s) => (
					<button
						key={s.n}
						className={`${styles.step} ${step === s.n ? styles.active : ''} ${step > s.n ? styles.done : ''}`}
						onClick={() => setStep(s.n)}
					>
						<span className={`${styles.stepNum} mono`}>{s.n}</span>
						<span className={`${styles.stepLabel} mono`}>{s.label}</span>
					</button>
				))}
			</div>

			<div className={styles.stepContent}>
				{step === 1 && (
					<>
						<h2 className={styles.stepTitle}>Select your GPU type</h2>
						<div className={styles.gpuSelect}>
							<button
								className={`${styles.gpuOption} ${gpuVendor === 'nvidia' ? styles.selected : ''}`}
								onClick={() => setGpuVendor('nvidia')}
							>
								<span className={styles.gpuBrand}>NVIDIA</span>
								<span className={`${styles.gpuDetail} mono`}>RTX 20-series or newer, 4 GB VRAM (6 GB for 4K)</span>
							</button>
							<button
								className={`${styles.gpuOption} ${gpuVendor === 'amd' ? styles.selected : ''}`}
								onClick={() => setGpuVendor('amd')}
							>
								<span className={styles.gpuBrand}>AMD</span>
								<span className={`${styles.gpuDetail} mono`}>RX 7800 XT+ (ROCm, Windows .exe or Linux Docker)</span>
							</button>
						</div>

						<h3 className={`${styles.subsectionTitle} mono`}>STANDALONE BINARY (Windows)</h3>
						<div className={styles.downloadRow}>
							<a
								href={`${HF_BASE}/corridorkey-node-${gpuVendor}-setup.exe`}
								target="_blank"
								rel="noopener"
								className={`${styles.downloadBtn} mono`}
							>
								<svg width="14" height="14" viewBox="0 0 16 16" fill="none">
									<path d="M8 1v9M4 7l4 4 4-4M2 13h12" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
								</svg>
								{gpuVendor === 'nvidia' ? 'NVIDIA' : 'AMD'} INSTALLER (.exe)
							</a>
							<a
								href={`${HF_BASE}/corridorkey-node-${gpuVendor}-win-x64.zip`}
								target="_blank"
								rel="noopener"
								className={`${styles.downloadBtn} ${styles.downloadSecondary} mono`}
							>
								Portable .zip
							</a>
						</div>
						<p className={`${styles.stepHint} mono`}>
							{gpuVendor === 'amd'
								? 'AMD binary ships with the HIP runtime bundled — no separate ROCm install required. Linux AMD users should use Docker (below).'
								: 'Linux NVIDIA users should use Docker (below) for easier GPU passthrough.'}
						</p>
						<button className={`${styles.btnPrimary} mono`} onClick={() => setStep(2)}>
							Next: Generate Token &rarr;
						</button>
					</>
				)}

				{step === 2 && (
					<>
						<h2 className={styles.stepTitle}>Generate an auth token</h2>
						<div className={styles.tokenForm}>
							<label className={styles.field}>
								<span className={`${styles.fieldLabel} mono`}>ORGANIZATION</span>
								<select className={`${styles.select} mono`} value={selectedOrgId} onChange={(e) => setSelectedOrgId(e.target.value)}>
									{userOrgs.map((org) => (
										<option key={org.org_id} value={org.org_id}>
											{org.name}
										</option>
									))}
								</select>
							</label>
							<label className={styles.field}>
								<span className={`${styles.fieldLabel} mono`}>NODE LABEL</span>
								<input
									type="text"
									className={`${styles.input} mono`}
									value={tokenLabel}
									onChange={(e) => setTokenLabel(e.target.value)}
									placeholder="e.g. My RTX 3090"
								/>
							</label>
							<button
								className={`${styles.btnPrimary} mono`}
								onClick={generateToken}
								disabled={tokenGenerating || !tokenLabel.trim()}
							>
								{tokenGenerating ? 'Generating...' : 'Generate Token'}
							</button>
						</div>

						{generatedToken && (
							<div className={styles.tokenResult}>
								<span className={`${styles.fieldLabel} mono`}>YOUR TOKEN (copy this — it won&apos;t be shown again)</span>
								<div className={styles.tokenDisplay}>
									<input type="text" readOnly value={generatedToken} className={`${styles.input} mono ${styles.tokenInput}`} />
									<button className={`${styles.btnCopy} mono`} onClick={() => copyToClipboard(generatedToken)}>
										COPY
									</button>
								</div>
							</div>
						)}
					</>
				)}

				{step === 3 && (
					<>
						<h2 className={styles.stepTitle}>Copy the Docker Compose file</h2>
						<div className={styles.composeWrap}>
							<div className={styles.composeHeader}>
								<span className={`${styles.composeLabel} mono`}>docker-compose.yml</span>
								<button className={`${styles.btnCopy} mono`} onClick={() => copyToClipboard(composeText)}>
									COPY
								</button>
							</div>
							<pre className={`${styles.composeCode} mono`}>{composeText}</pre>
						</div>
						<button className={`${styles.btnPrimary} mono`} onClick={() => setStep(4)}>
							Next: Run &rarr;
						</button>
					</>
				)}

				{step === 4 && (
					<>
						<h2 className={styles.stepTitle}>Start the node</h2>
						<div className={styles.runInstructions}>
							<div className={styles.runStep}>
								<span className={`${styles.runNum} mono`}>1</span>
								<div>
									<p>
										Save the compose file as <code className="mono">docker-compose.yml</code>
									</p>
								</div>
							</div>
							<div className={styles.runStep}>
								<span className={`${styles.runNum} mono`}>2</span>
								<div>
									<p>Run:</p>
									<Cmd>docker compose up -d</Cmd>
								</div>
							</div>
							<div className={styles.runStep}>
								<span className={`${styles.runNum} mono`}>3</span>
								<div>
									<p>
										The node will appear on the <Link href="/nodes">fleet page</Link> within 30 seconds
									</p>
								</div>
							</div>
						</div>

						{/* CRKY-193: distro-specific setup notes for users whose Docker install
						    doesn't come with the GPU runtime pre-configured. */}
						{gpuVendor === 'nvidia' ? (
							<details className={styles.distroNotes}>
								<summary className={`${styles.distroSummary} mono`}>
									Getting &quot;could not select device driver &apos;nvidia&apos;&quot; or similar?
								</summary>
								<div className={styles.distroBody}>
									<p className={styles.distroIntro}>
										Your Docker install needs the NVIDIA Container Toolkit and the CDI runtime configured. Below are the exact
										commands per distro. After running them, restart the container with{' '}
										<code className="mono">docker compose up -d --force-recreate</code>.
									</p>

									<h4 className={`${styles.distroTitle} mono`}>Ubuntu / Debian</h4>
									<Cmd>{NVIDIA_UBUNTU}</Cmd>

									<h4 className={`${styles.distroTitle} mono`}>Arch Linux / Manjaro</h4>
									<Cmd>{NVIDIA_ARCH}</Cmd>

									<h4 className={`${styles.distroTitle} mono`}>Fedora / RHEL / CentOS</h4>
									<Cmd>{NVIDIA_FEDORA}</Cmd>

									<h4 className={`${styles.distroTitle} mono`}>Verify it works</h4>
									<Cmd>docker run --rm --gpus all nvidia/cuda:12.6.0-base-ubuntu22.04 nvidia-smi</Cmd>
									<p className={styles.distroNote}>
										If that prints your GPU, the runtime is wired up and the CorridorKey node will work. If it errors, the problem
										is your Docker/driver install, not the node image.
									</p>
								</div>
							</details>
						) : (
							<details className={styles.distroNotes}>
								<summary className={`${styles.distroSummary} mono`}>
									Getting &quot;permission denied: /dev/kfd&quot; or no GPU detected?
								</summary>
								<div className={styles.distroBody}>
									<p className={styles.distroIntro}>
										AMD GPUs need ROCm drivers on the host (the container does not ship them) and the user running Docker must be
										in the <code className="mono">video</code> and <code className="mono">render</code> groups so the container can
										access <code className="mono">/dev/kfd</code> and <code className="mono">/dev/dri</code>.
									</p>

									<h4 className={`${styles.distroTitle} mono`}>Ubuntu 22.04 / 24.04</h4>
									<Cmd>{AMD_UBUNTU}</Cmd>

									<h4 className={`${styles.distroTitle} mono`}>Arch Linux / Manjaro</h4>
									<Cmd>{AMD_ARCH}</Cmd>

									<h4 className={`${styles.distroTitle} mono`}>Fedora / RHEL</h4>
									<Cmd>{AMD_FEDORA}</Cmd>

									<h4 className={`${styles.distroTitle} mono`}>Verify it works</h4>
									<Cmd>{`docker run --rm --device=/dev/kfd --device=/dev/dri --group-add video \\
  rocm/dev-ubuntu-22.04 rocminfo`}</Cmd>
									<p className={styles.distroNote}>
										If that prints your GPU agents, the runtime is wired up and the CorridorKey AMD node will work. If you see
										&quot;permission denied&quot; on <code className="mono">/dev/kfd</code>, you forgot to log out / back in after{' '}
										<code className="mono">usermod</code>. Windows AMD users should use the standalone{' '}
										<code className="mono">.exe</code> above (HIP runtime is bundled).
									</p>
								</div>
							</details>
						)}
					</>
				)}
			</div>

			{(activeTokens.length > 0 || revokedTokens.length > 0) && (
				<div className={styles.tokenSection}>
					<h3 className={`${styles.sectionTitle} mono`}>YOUR TOKENS</h3>
					{activeTokens.length > 0 && (
						<div className={styles.tokenList} data-tour="nodes-tokens">
							{activeTokens.map((t) => (
								<div className={styles.tokenRow} key={t.token_preview}>
									<span className={`${styles.tokenPreview} mono`}>{t.token_preview}</span>
									<span className={styles.tokenName}>{t.label}</span>
									{t.ip_changed_recently && (
										<span className={`${styles.tokenWarning} mono`} title="If you did not move this node, revoke the token and create a new one.">
											Used from a new address recently
										</span>
									)}
									{t.used_after_replacement_at && (
										<span className={`${styles.tokenWarning} mono`} title="Someone still uses this replaced token. Revoke it and create a new one.">
											Used after replacement, {new Date(t.used_after_replacement_at * 1000).toLocaleString()}
										</span>
									)}
									{t.last_ip && <span className={`${styles.tokenIp} mono`}>{t.last_ip}</span>}
									<span className={`${styles.tokenOrg} mono`}>{orgMap[t.org_id] || 'Unknown'}</span>
									{t.expires_at ? (
										<span className={`${styles.tokenStatus} ${styles.unused} mono`}>REPLACED</span>
									) : t.node_id ? (
										<span className={`${styles.tokenStatus} ${styles.connected} mono`}>CONNECTED</span>
									) : (
										<span className={`${styles.tokenStatus} ${styles.unused} mono`}>UNUSED</span>
									)}
										<button type="button" className={`${styles.btnRevoke} mono`} onClick={() => setRevokingToken(t)}>
										REVOKE
									</button>
								</div>
							))}
						</div>
					)}
					{revokedTokens.length > 0 && (
						<>
							<button className={`${styles.revokedToggle} mono`} onClick={() => setShowRevokedTokens(!showRevokedTokens)}>
								REVOKED ({revokedTokens.length}) {showRevokedTokens ? '▲' : '▼'}
							</button>
							{showRevokedTokens && (
								<div className={styles.tokenList}>
									{revokedTokens.map((t) => (
										<div className={`${styles.tokenRow} ${styles.revoked}`} key={t.token_preview}>
											<span className={`${styles.tokenPreview} mono`}>{t.token_preview}</span>
											<span className={styles.tokenName}>{t.label}</span>
											<span className={`${styles.tokenStatus} ${styles.revokedBadge} mono`}>REVOKED</span>
										</div>
									))}
								</div>
							)}
						</>
					)}
			{revokingToken && <ConfirmDialog danger title={`Revoke ${revokingToken.label}?`} body={revokingToken.node_id ? 'The connected node will be disconnected and will stop working until it is re-provisioned.' : 'This token is not currently connected to a node.'} confirmLabel="Revoke token" onCancel={() => setRevokingToken(null)} onConfirm={revokeToken} />}
				</div>
			)}
		</div>
	);
}
