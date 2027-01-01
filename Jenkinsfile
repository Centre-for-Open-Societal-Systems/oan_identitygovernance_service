// =============================================================================
//  Jenkinsfile - oan-identitygovernance-service (central RBAC)
//
//  Every branch:  lint the chart.
//  develop        -> build + push the image, package the chart with that image, deploy it to oan_dev
//                    (ci/deploy-helm.sh), its APISIX route chart (ci/deploy-gateway.sh), then publish both
//                    charts to repository/develop of oan-helm.
//  staging        -> promote what develop built from the same source tree (ci/package_chart.py promote: the image
//                    gets the <version>-staging.<build> tag, the chart is repackaged), then deploy both charts to
//                    the QA cluster (qa.oanstaging.com) with oan-qa-kubeconfig and publish to repository/staging.
//  main           -> builds nothing: staging's charts of this same source tree and its image get the version
//                    <version>-rc.<build>, are published to repository/main, and ci/package_chart.py release-uat
//                    opens the oan-helm pull request that moves the UAT release files
//                    (environments/ati/oan-identitygovernance-{service,gateway}.chart). Once the GitHub checks are
//                    green, both are installed on UAT (ATI oan-cluster) from that pull request's branch with
//                    uat-identitygovernance-kubeconfig. Merge staging into main with a
//                    merge commit, not squash.
//
//  Tags:  <version of pyproject.toml>-<branch>.<build>, e.g. 0.0.0-develop.2 (= chart version), like oan_a2c.
//  Credentials: aws-ecr-creds (ECR push/retag), oan-dev-kubeconfig / oan-qa-kubeconfig (file; the deployer
//               ServiceAccount, which needs the namespace in deployNamespaces of oan-helm's cluster-access values),
//               uat-identitygovernance-kubeconfig (file; environments/ati/rbac/identitygovernance-deployer-rbac.yaml
//               of oan-helm), oan-helm-fork-token (publishing the chart).
// =============================================================================
pipeline {
    agent any

    options {
        disableConcurrentBuilds()
        timeout(time: 105, unit: 'MINUTES')
    }

    environment {
        AWS_REGION        = 'ap-south-1'
        IMAGE_REGISTRY    = '379220350808.dkr.ecr.ap-south-1.amazonaws.com'
        ECR_REPO          = 'eoan/oan-identitygovernance-service/identitygovernance-service'
        RBAC_NAMESPACE    = 'identitygovernance'
        CHART_NAME        = 'oan-identitygovernance-service'
    }

    stages {

        stage('Resolve') {
            steps {
                checkout scm
                script {
                    // develop and staging: tag = chart version = <version>-<branch>.<build> (ci/package_chart.py version).
                    env.IMMUTABLE_TAG = "${env.BRANCH_NAME}-${env.BUILD_NUMBER}"
                    if (env.BRANCH_NAME == 'develop' || env.BRANCH_NAME == 'staging') {
                        env.IMMUTABLE_TAG = sh(returnStdout: true, script: 'python3 ci/package_chart.py version').trim()
                    }
                    env.MOVING_TAG = "${env.BRANCH_NAME}-latest"
                    env.FULL_IMAGE = "${env.IMAGE_REGISTRY}/${env.ECR_REPO}:${env.IMMUTABLE_TAG}"
                    echo "Branch ${env.BRANCH_NAME} -> tag ${env.IMMUTABLE_TAG}, image ${env.FULL_IMAGE}"
                }
            }
        }

        stage('Lint chart') {
            steps {
                sh '''
                    helm repo add openg2p https://openg2p.github.io/openg2p-helm >/dev/null
                    helm dependency build helm/oan-identitygovernance-service
                    helm lint helm/oan-identitygovernance-service \
                        -f helm/environments/dev/oan-identitygovernance-service.yaml
                    helm lint helm/oan-identitygovernance-service \
                        -f helm/environments/staging/oan-identitygovernance-service.yaml
                    helm lint helm/oan-identitygovernance-service \
                        -f helm/environments/uat/oan-identitygovernance-service.yaml
                    for env in dev staging uat; do
                        helm lint apisix/k8s -f "helm/environments/$env/oan-identitygovernance-gateway.yaml"
                    done
                '''
            }
        }

        stage('Build image') {
            when { branch 'develop' }
            steps {
                sh '''
                    DOCKER_BUILDKIT=1 docker build \
                        -t "$FULL_IMAGE" \
                        -t "$IMAGE_REGISTRY/$ECR_REPO:$MOVING_TAG" \
                        .
                    # Never push an image that cannot import the app
                    docker run --rm "$FULL_IMAGE" python -c "import app.main"
                '''
            }
        }

        stage('Push image') {
            when { branch 'develop' }
            steps {
                withCredentials([[
                    $class: 'AmazonWebServicesCredentialsBinding',
                    credentialsId: 'aws-ecr-creds'
                ]]) {
                    sh '''#!/usr/bin/env bash
                        set -euo pipefail
                        aws ecr get-login-password --region "$AWS_REGION" \
                            | docker login --username AWS --password-stdin "$IMAGE_REGISTRY"

                        # ECR does not create a repository on push.
                        aws ecr describe-repositories --region "$AWS_REGION" --repository-names "$ECR_REPO" >/dev/null 2>&1 \
                            || aws ecr create-repository --region "$AWS_REGION" --repository-name "$ECR_REPO" >/dev/null

                        docker push "$FULL_IMAGE"
                        docker push "$IMAGE_REGISTRY/$ECR_REPO:$MOVING_TAG"   # same digest -> ECR dedups
                        docker rmi "$FULL_IMAGE" "$IMAGE_REGISTRY/$ECR_REPO:$MOVING_TAG" || true
                        echo "Pushed image for ${BRANCH_NAME}"
                    '''
                }
            }
        }

        // The chart with this build's image in its values; the deploy installs this archive and
        // the same archive is published to oan-helm afterwards.
        // staging: `promote` instead of `package`: develop's chart for this source tree, its image tagged for staging.
        stage('Package chart') {
            when { anyOf { branch 'develop'; branch 'staging' } }
            steps {
                script {
                    env.IMAGE_TAG = env.IMMUTABLE_TAG
                    env.SOURCE_COMMIT = sh(returnStdout: true, script: 'git rev-parse --verify HEAD').trim()
                    env.COMMIT_SUBJECT = sh(returnStdout: true, script: 'git log -1 --pretty=%s').trim()
                    // With the registry: promote only tags images whose repository names ECR.
                    env.IMAGE_REPOSITORY = "${env.IMAGE_REGISTRY}/${env.ECR_REPO}"
                }
                withCredentials([[
                    $class: 'AmazonWebServicesCredentialsBinding',
                    credentialsId: 'aws-ecr-creds'
                ]]) {
                    script {
                        if (env.BRANCH_NAME == 'staging') {
                            // The workspace holds the staging branch only; promote needs the develop commits the chart index names.
                            withCredentials([gitUsernamePassword(credentialsId: scm.userRemoteConfigs[0].credentialsId, gitToolName: 'Default')]) {
                                sh 'git fetch --quiet --no-tags origin +refs/heads/develop:refs/remotes/origin/develop'
                            }
                        }
                    }
                    sh "python3 ci/package_chart.py ${env.BRANCH_NAME == 'staging' ? 'promote' : 'package'}"
                }
                // The deploy stage runs on the VPN deploy agent, which gets the archive from here.
                stash name: 'built-chart', includes: 'built-chart/**'
            }
        }

        // The route chart (apisix/k8s) is packaged and published like the app chart, with the version of the build.
        stage('Package gateway chart') {
            when {
                beforeAgent true
                anyOf { branch 'develop'; branch 'staging' }
            }
            steps {
                sh 'python3 ci/package_chart.py gateway-package'
                stash name: 'built-gateway-chart', includes: 'built-gateway-chart/**'
            }
        }

        stage('develop → oan_dev (helm)') {
            when { beforeAgent true; branch 'develop' }
            agent { label 'oan-ci-deploy' }   // VPN agent with helm and kubectl that reaches the oan_dev API
            options { timeout(time: 20, unit: 'MINUTES') }
            steps {
                checkout scm
                sh 'rm -rf built-chart'
                unstash 'built-chart'
                withCredentials([file(credentialsId: 'oan-dev-kubeconfig', variable: 'KUBECONFIG')]) {
                    sh 'bash ci/deploy-helm.sh'
                }
            }
        }

        // The APISIX route of the public host (chart apisix/k8s), after the app deploy.
        stage('develop → gateway (apisix)') {
            when { beforeAgent true; branch 'develop' }
            agent { label 'oan-ci-deploy' }
            options { timeout(time: 15, unit: 'MINUTES') }
            steps {
                checkout scm
                sh 'rm -rf built-gateway-chart'
                unstash 'built-gateway-chart'
                withCredentials([file(credentialsId: 'oan-dev-kubeconfig', variable: 'KUBECONFIG')]) {
                    sh 'bash ci/deploy-gateway.sh'
                }
            }
        }

        // staging -> Helm release `identitygovernance` on the QA cluster from the promoted archive, then its APISIX routes.
        stage('staging → QA cluster (helm)') {
            when { beforeAgent true; branch 'staging' }
            agent { label 'oan-ci-deploy' }   // VPN agent with helm and kubectl; must reach the QA API
            options { timeout(time: 20, unit: 'MINUTES') }
            steps {
                checkout scm
                sh 'rm -rf built-chart'
                unstash 'built-chart'
                withCredentials([file(credentialsId: 'oan-qa-kubeconfig', variable: 'KUBECONFIG')]) {
                    sh 'DEPLOY_ENV=staging bash ci/deploy-helm.sh'
                }
            }
        }

        stage('staging → QA cluster (apisix)') {
            when { beforeAgent true; branch 'staging' }
            agent { label 'oan-ci-deploy' }
            options { timeout(time: 15, unit: 'MINUTES') }
            steps {
                checkout scm
                sh 'rm -rf built-gateway-chart'
                unstash 'built-gateway-chart'
                withCredentials([file(credentialsId: 'oan-qa-kubeconfig', variable: 'KUBECONFIG')]) {
                    sh 'GATEWAY_VALUES=helm/environments/staging/oan-identitygovernance-gateway.yaml bash ci/deploy-gateway.sh'
                }
            }
        }

        stage('Verify') {
            when { beforeAgent true; anyOf { branch 'develop'; branch 'staging' } }
            agent { label 'oan-ci-deploy' }
            steps {
                sh '''
                    host="identitygovernance-service.development.oanstaging.com"
                    [ "$BRANCH_NAME" = "staging" ] && host="identitygovernance-service.qa.oanstaging.com"
                    url="https://$host/ping"
                    for i in $(seq 1 10); do
                        code=$(curl -s -o /dev/null -w "%{http_code}" -m 10 "$url" || true)
                        echo "attempt $i: $url -> $code"
                        case "$code" in 2??|401|403) exit 0 ;; esac
                        sleep 6
                    done
                    echo "identitygovernance service did not answer at $url"
                    exit 1
                '''
            }
        }

        // Adds the archive built by 'Package chart' to repository/<channel>/ of oan-helm, only after the deploy succeeded.
        stage('Publish chart') {
            when { anyOf { branch 'develop'; branch 'staging' } }
            steps {
                // UNSTABLE, not failed: the image is already deployed.
                catchError(buildResult: 'UNSTABLE', stageResult: 'UNSTABLE') {
                    withCredentials([usernamePassword(credentialsId: 'oan-helm-fork-token', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
                        sh 'python3 ci/package_chart.py publish'
                    }
                }
            }
        }

        stage('Publish gateway chart') {
            when {
                beforeAgent true
                anyOf { branch 'develop'; branch 'staging' }
            }
            steps {
                catchError(buildResult: 'UNSTABLE', stageResult: 'UNSTABLE') {
                    withCredentials([usernamePassword(credentialsId: 'oan-helm-fork-token', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
                        sh 'python3 ci/package_chart.py gateway-publish'
                    }
                }
            }
        }

        // main equals staging, so its image and charts exist already: they only get the -rc version. The last stage installs
        // them on UAT from the branch of the oan-helm pull request, with helm/environments/uat. Merge that pull request once
        // the build is green, so oan-helm records what UAT runs.
        stage('main → release candidate charts') {
            when { branch 'main' }
            steps {
                script {
                    env.IMMUTABLE_TAG = sh(returnStdout: true, script: 'python3 ci/package_chart.py version').trim()
                    env.IMAGE_TAG = env.IMMUTABLE_TAG
                    env.SOURCE_COMMIT = sh(returnStdout: true, script: 'git rev-parse --verify HEAD').trim()
                    env.COMMIT_SUBJECT = sh(returnStdout: true, script: 'git log -1 --pretty=%s').trim()
                    env.IMAGE_REPOSITORY = "${env.IMAGE_REGISTRY}/${env.ECR_REPO}"
                    // The workspace holds main only; promote needs the staging and develop commits the chart index names.
                    withCredentials([gitUsernamePassword(credentialsId: scm.userRemoteConfigs[0].credentialsId, gitToolName: 'Default')]) {
                        sh 'git fetch --quiet --no-tags origin +refs/heads/staging:refs/remotes/origin/staging +refs/heads/develop:refs/remotes/origin/develop'
                    }
                }
                withCredentials([[
                    $class: 'AmazonWebServicesCredentialsBinding',
                    credentialsId: 'aws-ecr-creds'
                ]]) {
                    sh 'python3 ci/package_chart.py promote'
                }
                sh 'python3 ci/package_chart.py gateway-package'
                withCredentials([usernamePassword(credentialsId: 'oan-helm-fork-token', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
                    sh 'python3 ci/package_chart.py publish'
                    sh 'python3 ci/package_chart.py gateway-publish'
                }
            }
        }

        stage('main → UAT release PR (oan-helm)') {
            when { branch 'main' }
            steps {
                withCredentials([usernamePassword(credentialsId: 'oan-helm-fork-token', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
                    sh 'python3 ci/package_chart.py release-uat'
                }
            }
        }

        // Nothing reaches UAT unless every GitHub check of this commit passed, as in oan_farmer_app_service. It waits up to 30
        // minutes for running ones, here and not in the next stage, which holds the only executor of its label.
        stage('main → checks green') {
            when { branch 'main' }
            steps {
                withCredentials([usernamePassword(credentialsId: 'oan-helm-fork-token', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
                    sh '''#!/usr/bin/env bash
                        set -euo pipefail
                        check=$(mktemp)
                        trap 'rm -f "$check"' EXIT
                        curl -fsSL --retry 3 -o "$check" \
                            https://raw.githubusercontent.com/Centre-for-Open-Societal-Systems/oan-helm/main/scripts/ci/require_green_checks.sh
                        bash "$check" Centre-for-Open-Societal-Systems/oan_identitygovernance_service HEAD
                    '''
                }
            }
        }

        // Every merge to main is installed on UAT, from the branch the release pull request was opened with: only the service and its route,
        // never the UI, which has its own repository and release. The script stops before any change when the
        // cluster is not oan-cluster, the version cannot be told to be newer than what UAT runs (the first -rc after a -staging
        // version of the same N.N.N is installed by hand), or the dry run fails. After a failed install, fix the cause and
        // start a build of main by hand (only that may upgrade a failed release).
        stage('main → UAT oan-cluster (helm)') {
            when { beforeAgent true; branch 'main' }
            // The registries' prod deploys run here: ATI allows only the Jenkins controller's address. It has one executor,
            // shared with them, and neither helm nor kubectl: both run from the images those deploys use. Never build here.
            agent { label 'ati-prod-deploy' }
            options { timeout(time: 60, unit: 'MINUTES') }
            steps {
                script {
                    env.RETRY_FAILED = currentBuild.getBuildCauses('hudson.model.Cause$UserIdCause').isEmpty() ? '0' : '1'
                }
                withCredentials([file(credentialsId: 'uat-identitygovernance-kubeconfig', variable: 'KUBECONFIG')]) {
                    sh '''#!/usr/bin/env bash
                        set -euo pipefail
                        release="uat/oan-identitygovernance-service-$IMMUTABLE_TAG"
                        rm -rf oan-helm-uat uat-tools
                        trap 'rm -rf "$WORKSPACE/oan-helm-uat" "$WORKSPACE/uat-tools"' EXIT
                        git clone --quiet --depth 1 --filter=blob:none --sparse --no-checkout --branch "$release" \
                            https://github.com/Centre-for-Open-Societal-Systems/oan-helm.git oan-helm-uat
                        cd oan-helm-uat
                        git sparse-checkout set scripts/ci environments/ati
                        git checkout --quiet "$release"

                        # Commands on PATH, not functions: oan-helm's scripts start shells of their own. Temporary files
                        # go under the workspace, the only folder the containers see.
                        mkdir -p "$WORKSPACE/uat-tools/tmp"
                        tool() {
                            {
                                echo '#!/bin/sh'
                                echo 'exec docker run --rm -i --network host -u "$(id -u):$(id -g)" -e HOME=/tmp -e KUBECONFIG=/kubeconfig -v "$KUBECONFIG:/kubeconfig:ro" -v "$WORKSPACE:$WORKSPACE" -w "$PWD" '"$2"' "$@"'
                            } > "$WORKSPACE/uat-tools/$1"
                            chmod +x "$WORKSPACE/uat-tools/$1"
                        }
                        tool helm alpine/helm:3.19.0
                        tool kubectl registry.k8s.io/kubectl:v1.31.4
                        export PATH="$WORKSPACE/uat-tools:$PATH" TMPDIR="$WORKSPACE/uat-tools/tmp"

                        bash scripts/ci/deliver_uat_app.sh identitygovernance identitygovernance identitygovernance-gateway
                    '''
                }
            }
        }
    }

    post {
        failure {
            echo "oan-identitygovernance-service ${env.BRANCH_NAME} build failed."
        }
    }
}
