pipeline {
    agent { label 'nexus-linux' }
    options {
        skipDefaultCheckout()
        disableConcurrentBuilds()
        timeout(time: 50, unit: 'MINUTES')
        buildDiscarder(logRotator(numToKeepStr: '12', artifactNumToKeepStr: '3'))
    }
    stages {
        stage('Checkout') {
            steps {
                deleteDir()
                checkout scm
                sh 'git rev-parse HEAD'
                script {
                    env.NEEDS_CHANNEL = sh(returnStdout: true, script: '''#!/bin/sh
                        set -eu
                        base=${GIT_PREVIOUS_SUCCESSFUL_COMMIT:-}
                        if [ -z "$base" ] && ! git diff --quiet origin/main HEAD; then
                            base=$(git merge-base origin/main HEAD)
                        fi
                        if [ -z "$base" ] || ! git rev-parse --verify "$base^{commit}" >/dev/null 2>&1; then
                            echo yes
                        elif git diff --quiet "$base" HEAD -- channels/wechat_desktop contracts src/nexus/contracts src/nexus/modules/conversation/interface src/nexus/bootstrap/access.py src/nexus/bootstrap/api.py; then
                            echo no
                        else
                            echo yes
                        fi
                    ''').trim()
                    env.CHECKED_SHA = sh(returnStdout: true, script: 'git rev-parse HEAD').trim()
                    if (env.NEEDS_CHANNEL == 'yes') {
                        sh '''
                            set -eu
                            mkdir -p tmp
                            git archive --format=tar.gz --output=tmp/windows-ci-source.tar.gz HEAD
                            git rev-parse HEAD > tmp/windows-ci.commit
                        '''
                        stash name: 'windows-ci-source',
                            includes: 'tmp/windows-ci-source.tar.gz,tmp/windows-ci.commit'
                    }
                }
            }
        }
        stage('Platform checks') {
            steps {
                sh 'uv sync --locked --python python3.12'
                sh 'uv run --locked python scripts/gate.py'
                sh 'uv run --locked python scripts/check_doc_links.py'
            }
        }
        stage('Integration') {
            steps { sh 'uv run --locked python scripts/ci_integration.py' }
            post { always { junit testResults: 'reports/ci/*.xml', allowEmptyResults: false } }
        }
        stage('Windows channel') {
            when { expression { env.NEEDS_CHANNEL == 'yes' } }
            steps {
                timeout(time: 20, unit: 'MINUTES') {
                    node('nexus-windows') {
                        ws("${pwd()}-wechat-ci") {
                            deleteDir()
                            unstash 'windows-ci-source'
                            bat '''
                                powershell -NoProfile -Command "if ((Get-Content -Raw -LiteralPath 'tmp/windows-ci.commit').Trim() -ne $env:CHECKED_SHA) { exit 1 }" || exit /b 1
                                tar -xzf tmp/windows-ci-source.tar.gz
                            '''
                            withEnv(['UV_LINK_MODE=copy']) {
                                bat 'uv run --locked python scripts/ci_integration.py --channel'
                            }
                            junit 'reports/ci/channel.xml'
                        }
                    }
                }
            }
        }
        stage('Offline package') {
            steps {
                sh 'bash deploy/build-release.sh'
                archiveArtifacts artifacts: 'dist/nexus-*.tar.gz', fingerprint: true
            }
        }
    }
}
