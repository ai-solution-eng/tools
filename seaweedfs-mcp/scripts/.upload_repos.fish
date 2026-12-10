set -gx S3_SECRET_KEY (ksea get secret seaweedfs-s3-identity -o jsonpath='{.data.seaweedfs_s3_config}' | base64 -d | jq -r '.identities[0].credentials[0].secretKey')

set -g R rclone --ca-cert ~/.dsh/certs/pcai-aie-root-ca.crt \
    --s3-provider Other \
    --s3-endpoint https://seaweedfs-s3.pcai-se-ai-application.hst.rdlabs.hpecorp.net \
    --s3-access-key-id seaweedfs --s3-secret-access-key $S3_SECRET_KEY \
    --s3-region us-east-1 --s3-force-path-style \
    --transfers 32 --checkers 32 --stats-one-line

function backup-repo --description 'mirror one codebase to andrew-bucket'
    set -l stamp 2026-12-09
    set -l src (string replace -r '^/' '' -- $argv[1])
    set -l name (basename $src)
    $R copy ~/Code/HPE/$src :s3:andrew-bucket/andrew-code-backups/$stamp/$name \
        --filter '- .DS_Store' --filter '- **/.env*' \
        --filter '+ /.*' \
        --filter '- .*/**' --filter '- **/.*/**' \
        --filter '+ **/local/README.md' --filter '+ **/local/values.example.yaml' \
        --filter '+ **/local/secrets.template.yaml' \
        --filter '- **/local/**' \
        --filter '- **/node_modules/**' --filter '- **/__pycache__/**' --filter '- *.pyc' \
        --filter '- qdrant_storage/**' --filter '- uploads_for_test_dataset/**' --filter '- data/**'
end

for repo in ModelBenchmarker ModelManager MooncakePCAI MultimodalRAG PCAI_LLM \
            SQLhandler SeaweedFS Speech2SpeechOnboardingProject mcp_servers \
            Hackathons/Team2026/aegis
    echo "=== $repo"
    backup-repo $repo
end


