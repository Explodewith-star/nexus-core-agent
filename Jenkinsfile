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
        stage('Offline package') {
            steps {
                sh 'bash deploy/build-release.sh'
                archiveArtifacts artifacts: 'dist/nexus-*.tar.gz', fingerprint: true
            }
        }
    }
}
