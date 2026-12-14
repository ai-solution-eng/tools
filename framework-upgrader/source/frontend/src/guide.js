// Generic upgrade guidance shown in the "Guide" view and the pre-upgrade checklist.
// `tool` says which part of this app covers the item (shown as a hint next to it).

export const HOW = {
  lead: 'On an upgrade, every setting stored with the app wins over the new chart\'s defaults.',
  layers: [
    'The values.yaml inside the new chart (its defaults).',
    'The values stored in the app\'s EzAppConfig (spec.values). Any key here overrides the chart.',
  ],
  note: 'The import wizard usually saves the chart\'s whole values.yaml into spec.values, so every key, image tags included, is a frozen copy of the install-day defaults. The platform Upgrade button changes only spec.chartVersion: the new templates arrive, the new defaults do not.',
  platform: [
    ['Timeout', 'each Helm attempt waits up to 45 minutes (Helm\'s own default is 5).'],
    ['Retries', 'backoffLimit 3, so a broken upgrade can run for over 2 hours.'],
    ['Evidence', 'the Helm Job is deleted 1 hour after it ends; status.failureReason is then the only record.'],
    ['Silence', 'Helm prints nothing until it finishes, so watch the app namespace, not the Job log.'],
  ],
};

export const BEFORE = [
  { id: 'ready', text: 'The app is Ready; no pending Helm release; no Helm Job running in the operator namespace.', tool: 'Pre-flight' },
  { id: 'backup', text: 'Back up every database the app owns and check the dump opens.', tool: 'Database dump (step 3)' },
  { id: 'record', text: 'Record what the stateful pods run: database version and image digest.', tool: 'Live namespace' },
  { id: 'diff', text: 'Diff the stored values against the new chart\'s values.yaml.', tool: 'Step 2 plan' },
  { id: 'apptag', text: 'Remove pinned app image tags from the stored values, so the app image follows the new chart.', tool: 'Step 2 site changes' },
  { id: 'secrets', text: 'Keep keys, passwords, salts, encryption keys and CA mounts exactly as they are.', tool: 'Playbook: must never change' },
  { id: 'pin', text: 'Pin database and other stateful images to what runs today, by digest.', tool: 'Pin what\'s running' },
  { id: 'read', text: 'Read the new chart\'s changes to database images, migrations, probes, storage and CRDs.', tool: 'Risks & changes' },
  { id: 'images', text: 'Check the new image tags exist and pull them onto the target nodes ahead of time.', tool: 'Pre-pull' },
  { id: 'deps', text: 'Check apps that depend on this one and pick a time they can take a short outage.', tool: 'Schedule' },
];

export const DURING = [
  'Lower the Helm timeout (about 15 minutes) and attempts (1) for this run.',
  'Watch the app namespace: stateful pods must not restart or change image.',
  'Watch the Helm Job and its log in the operator namespace.',
];

export const AFTER = [
  'App Ready on the new version; wanted version = running version.',
  'Database major version unchanged.',
  'The new app image is actually running, not the old tag.',
  'Log in, check stored data (users, keys, settings) and make one end-to-end call.',
  'Pin stateful images by digest and trim stored values down to site settings only.',
];

export const GOTCHAS = [
  ['Stored image tag', 'Upgrade succeeds, pods still run the old image', 'image.tag frozen in stored values overrides the new chart', 'Remove app image tags from stored values; charts ship image.tag: ""'],
  ['Database major version change', 'Database pod crash-loops: database files are incompatible with server', 'Bundled database image is a different major than the data on the PVC', 'Never change a database major in a chart upgrade; pin by digest'],
  ['Floating latest image', 'A reschedule or reinstall starts a different version months later', 'latest resolves to whatever is current on the day of the pull', 'Pin the running build by digest'],
  ['Retired registry tags', 'ImagePullBackOff on a reinstall or a new node', 'Versioned tags removed from the public registry', 'Pin by digest or mirror into the local registry'],
  ['Slow image pull', 'Upgrade times out and rolls back though nothing is wrong', 'Large image pulled inside the Helm timeout', 'Pre-pull images on the nodes first'],
  ['Migration job races the database', 'First migration pod fails, app shows critical', 'Pre-install hook runs before the database is ready', 'Let the app migrate at startup, or gate the job on database readiness'],
  ['Schema never created', 'App crashes with relation ... does not exist', 'Migration job off and app migration disabled', 'Exactly one owner runs migrations'],
  ['Immutable fields', 'field is immutable', 'Plain Job, or StatefulSet selector / claim template changed', 'Jobs as Helm hooks; never change StatefulSet selectors or claim templates'],
  ['CRDs in templates/', 'no matches for kind ... on install', 'Helm maps resources before the CRDs exist', 'Ship CRDs in crds/; apply new CRDs before upgrading'],
  ['Large CRDs', 'Installer job OOMKilled (exit 137)', 'Installer runs with a small memory limit', 'Strip CRD descriptions or install CRDs separately'],
  ['Stale health', 'App critical while all pods are fine', 'Health snapshot taken before failed hook pods were cleaned up', 'Wait for the next check; never edit .status'],
  ['Rollback does not undo data', 'App back on old version but errors on the newer schema', '--atomic restores manifests, not the database schema', 'Back up the database before every upgrade'],
];

export const ON_FAILURE = [
  ['Diagnose', 'status.failureReason on the EzAppConfig, the Helm Job log, helm history, and the crashing pod\'s previous log and events.'],
  ['Stop the retries', 'Set the wanted version back to the running version (and revert values you changed): use Stop or Restore here.'],
  ['End an outage at once', 'If a stateful pod crashed, put its previous image back and delete the crashing pod. The data stays on the PVC; never delete the PVC, StatefulSet or namespace.'],
  ['Make the fix durable', 'Put the fix in values (for example a database image pin); direct patches are overwritten by the next Helm run.'],
  ['Restore data only if needed', 'Restore the database dump only if the schema was already migrated and the old version cannot read it.'],
];

export const SAFE = [
  ['spec.chartVersion, spec.values, spec.options, spec.backoffLimit', 'Yes, preferred'],
  ['Helm Job in the operator namespace', 'With care: killing it skips the --atomic rollback'],
  ['pending-* Helm release secrets', 'Only when no Job is running'],
  ['deployed / superseded Helm secrets, .status, the EzAppConfig itself', 'No'],
];

export const AUTHOR = [
  ['App image follows appVersion', 'Ship image.tag: "" and use {{ .Values.image.tag | default .Chart.AppVersion }}.'],
  ['Bundled databases never change major version', 'Keep the database image and sub-chart that existing installs run; a new major is a dump-and-restore.'],
  ['Guard the database image', 'On upgrade, lookup the existing StatefulSet and fail if the rendered image differs, unless it is the same build by digest or an explicit override is set.'],
  ['No floating tags for stateful images', 'Prefer a digest; latest only with the guard in place.'],
  ['One migration owner', 'The app at startup, or a Helm-hook Job; never both, never neither.'],
  ['Jobs are Helm hooks', 'pre-install,pre-upgrade with before-hook-creation; never plain release resources.'],
  ['Stable StatefulSets', 'Never change selectors, serviceName or volumeClaimTemplates between versions.'],
  ['CRDs go in crds/', 'Strip descriptions if large; Helm never upgrades crds/.'],
  ['Site settings out of defaults', 'Domains, keys and passwords use placeholders, so stored values stay small.'],
  ['Diff before publishing', 'Compare old and new values.yaml key by key; read every changed image, probe, migration and storage key.'],
];
