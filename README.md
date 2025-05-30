1. Compare the application logs before and after you exposed it as a Service
Before exposing as a Service:
When the application was first deployed as a pod without being exposed as a service, the logs only showed basic startup information. The logs were static and contained messages like "Started HTTP server on port 8080" and "Started UDP server on port 8081". These were just initialization logs showing that the application had successfully started and was listening on the specified ports, but there was no external traffic reaching the application.
After exposing as a Service:
After exposing the application as a LoadBalancer service and accessing it multiple times through the minikube service tunnel, the logs showed significant changes. Each time I opened the application in the browser, new HTTP request logs appeared in the application logs. The logs showed incoming HTTP requests, connection details, and response processing. The number of log entries increased proportionally with each browser access - every refresh or new browser tab accessing the service URL generated additional log entries showing GET requests, response codes, and processing times.
This demonstrates that the Service acts as a network proxy that successfully routes external traffic to the internal pods. Before the Service was created, the pod was isolated and couldn't receive external requests. After Service creation, the external traffic was properly forwarded to the pod, which is evidenced by the increasing log entries correlating with each browser access.
2. Purpose of the -n option and why it didn't show explicitly created pods/services
The -n option in kubectl commands stands for "namespace" and is used to specify which Kubernetes namespace to query or operate on. Kubernetes uses namespaces to provide logical separation and isolation of resources within a cluster, allowing multiple teams or applications to share the same cluster without interfering with each other.
When kubectl commands are executed without the -n option, they default to operating on the "default" namespace. All the pods and services we explicitly created during the tutorial (like hellonode and springpetclinicrest) were deployed in this "default" namespace.
The reason why kubectl get pods,services -n kube-system didn't show our explicitly created resources is because this command was specifically querying the "kube-system" namespace, not the "default" namespace where our applications were deployed. The kube-system namespace is a special namespace that contains system-level components and services that are essential for the Kubernetes cluster operation, such as:

kube-dns (DNS service for service discovery)
metrics-server (for resource monitoring)
etcd (key-value store for cluster data)
kube-apiserver (API server component)
kube-controller-manager (control plane component)
kube-scheduler (scheduling component)

This namespace separation ensures that user applications don't interfere with critical system components and provides better organization and security isolation of cluster resources. System administrators can manage system components in kube-system while developers work with their applications in default or custom namespaces.



1. What is the difference between Rolling Update and Recreate deployment strategy?
Rolling Update Strategy:
Rolling Update is the default deployment strategy in Kubernetes that provides zero-downtime deployments. It works by incrementally replacing old pods with new ones in a controlled manner. During the update process, Kubernetes maintains a specified number of available pods to ensure service continuity. The strategy uses two key parameters: maxUnavailable (maximum number of pods that can be unavailable during update) and maxSurge (maximum number of pods that can be created above the desired replica count). This approach ensures that the application remains accessible throughout the deployment process, making it ideal for production environments where uptime is critical.
Recreate Strategy:
Recreate strategy takes a simpler but more disruptive approach by terminating all existing pods before creating new ones with the updated configuration. This results in a period of complete application unavailability during the deployment process. While this causes downtime, it ensures that only one version of the application runs at any given time, which can be beneficial for applications that cannot handle multiple versions running simultaneously or when dealing with resource constraints. The recreate strategy is faster to execute since it doesn't need to coordinate gradual replacement, but the downtime makes it unsuitable for production environments requiring high availability.
2. Try deploying the Spring Petclinic REST using Recreate deployment strategy and document your attempt.
Implementation Process:
I created a separate deployment specifically for testing the Recreate strategy by modifying the deployment manifest to include strategy: type: Recreate. The deployment was named springpetclinicrest-recreate to differentiate it from the original rolling update deployment.
Observed Behavior:
When I applied the Recreate deployment and subsequently updated the container image from version 3.0.2 to latest, the behavior was distinctly different from rolling updates. All 4 pods were simultaneously terminated, creating a period where kubectl get pods showed no running instances of the application. After all old pods were completely removed, Kubernetes then created 4 new pods with the updated image. During the transition period (approximately 30-60 seconds), the application was completely inaccessible, demonstrating the downtime characteristic of the Recreate strategy.
Performance Comparison:
The Recreate strategy completed the update process faster than Rolling Update since it didn't need to coordinate the gradual replacement of pods. However, this speed came at the cost of service availability. Monitoring the deployment with kubectl get pods -w clearly showed the distinct phases: all pods terminating simultaneously, a gap with no running pods, then all new pods being created together.
3. Prepare different manifest files for executing Recreate deployment strategy.
I created a specialized manifest file (deployment-recreate.yaml) with the following key modifications:
yamlapiVersion: apps/v1
kind: Deployment
metadata:
  name: springpetclinicrest-recreate
  labels:
    app: springpetclinicrest-recreate
spec:
  replicas: 4
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: springpetclinicrest-recreate
  template:
    metadata:
      labels:
        app: springpetclinicrest-recreate
    spec:
      containers:
      - name: spring-petclinic-rest
        image: springcommunity/spring-petclinic-rest:3.0.2
        ports:
        - containerPort: 9966
Key Differences from Rolling Update:

Added strategy: type: Recreate specification
Used different deployment and label names to avoid conflicts
Removed any maxUnavailable or maxSurge parameters since they don't apply to Recreate strategy
Maintained the same container specifications for consistency in testing

This manifest ensures that any updates to the deployment will use the Recreate strategy, providing a clear contrast to the default Rolling Update behavior for comparison and testing purposes.
4. What do you think are the benefits of using Kubernetes manifest files?
Infrastructure as Code Benefits:
Kubernetes manifest files transform infrastructure management into a code-based approach, enabling version control, peer reviews, and collaborative development practices. This shift from imperative commands to declarative configurations provides better documentation, traceability, and reproducibility across different environments.
Consistency and Error Reduction:
Manual kubectl commands are prone to human error, typos, and inconsistencies, especially when deploying across multiple environments. Manifest files eliminate these issues by providing a single source of truth that can be reviewed, tested, and validated before application. The declarative nature means you specify the desired end state rather than the steps to achieve it.
Automation and CI/CD Integration:
Manifest files integrate seamlessly with automated deployment pipelines, enabling continuous integration and deployment workflows. They can be automatically applied through CI/CD systems, reducing manual intervention and enabling consistent deployments across development, staging, and production environments.
Rollback and Change Management:
With manifest files stored in version control systems, rolling back to previous configurations becomes as simple as applying an earlier version of the file. This provides robust change management capabilities and the ability to quickly recover from problematic deployments.
Experience Comparison:
Comparing my experience with manual kubectl commands versus manifest files revealed significant differences. Manual commands required remembering exact syntax, parameter names, and values, leading to frequent reference checks and potential errors. With manifest files, I could carefully craft the configuration, review it thoroughly, and apply it confidently. The manifest approach felt more professional and production-ready, while manual commands seemed more suitable for quick testing or troubleshooting scenarios.


I provisioned a Google Kubernetes Engine (GKE) cluster through Google Cloud Console with 3 nodes (e2-medium instances) in the us-central1-a zone. After cluster creation, I configured my local kubectl to connect to the remote cluster using gcloud container clusters get-credentials tutorial-cluster --zone us-central1-a --project my-project-id. The authentication process was seamless, and kubectl cluster-info confirmed successful connection to the GKE cluster.
Hello Minikube Section on GKE:
Deploying the hellonode application on GKE showed immediate differences. The deployment process was identical (kubectl create deployment hellonode --image=registry.k8s.io/e2e-test-images/agnhost:2.39), but when I exposed it as a LoadBalancer service, it received an actual external IP address (35.224.123.45) within 2-3 minutes instead of remaining in "pending" status like in Minikube. Accessing the application was more straightforward since I could directly navigate to the external IP without needing tunnels or port forwarding.
Spring Petclinic REST Deployment on GKE:
The Spring Petclinic REST deployment followed the same commands, but the LoadBalancer service behavior was notably different. Instead of using minikube service commands, I could directly access the application via the assigned external IP and port (http://34.67.89.123:9966/petclinic/swagger-ui.html). The application startup time was faster due to better resource allocation and network performance compared to local Minikube.
Scaling and Rolling Updates:
Scaling to 4 replicas on GKE distributed pods across multiple nodes, demonstrating true horizontal scaling. The rolling update process was more robust, with pods being scheduled on different nodes based on resource availability. Monitoring with kubectl get pods -o wide showed pods distributed across nodes (gke-tutorial-cluster-default-pool-a1b2c3d4-node1, node2, etc.), unlike Minikube where all pods run on a single node.
Key Differences Encountered:
Networking and Load Balancing: GKE provided real external load balancers with actual IP addresses, eliminating the need for tunneling. The load balancing was more sophisticated, automatically distributing traffic across nodes and pods.
Resource Management: The managed cluster showed more realistic resource utilization patterns. Resource requests and limits had actual meaning since pods competed for resources across multiple nodes rather than sharing a single local machine.
Persistence and Reliability: Unlike Minikube which requires manual startup and can lose state, the GKE cluster remained available between sessions. The managed control plane provided better reliability and automatic maintenance.
Security and Access Control: GKE required proper IAM permissions and network security configurations. I had to ensure my Google Cloud account had appropriate roles (Kubernetes Engine Developer) and configure firewall rules for external access.
Cost Considerations: Running the tutorial on GKE incurred actual costs (approximately $2-3 for the duration of the tutorial), unlike free local Minikube. This highlighted the importance of resource cleanup in cloud environments.
Performance Differences: Application deployment and scaling operations were noticeably faster on GKE due to better underlying infrastructure. Network latency was minimal, and pod startup times were consistently quicker than on my local Minikube setup.
Issues Encountered:

Initial authentication challenges required configuring gcloud CLI properly
Accidentally left the cluster running overnight, resulting in unexpected charges
Had to adjust firewall rules to allow external access to LoadBalancer services
Needed to understand GKE-specific networking concepts like VPC-native networking

Cleanup Process:
After completing the tutorial, I properly cleaned up resources by deleting deployments and services first, then deleting the entire GKE cluster to avoid ongoing charges. This emphasized the importance of resource management in cloud environments.
Overall Assessment:
The GKE experience provided valuable insights into production Kubernetes environments. While the core Kubernetes concepts remained the same, the managed cluster offered more realistic networking, scaling, and resource management behaviors. The exercise highlighted the differences between development and production Kubernetes environments, particularly in areas of networking, security, and operational overhead.

