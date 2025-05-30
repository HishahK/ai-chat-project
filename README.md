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


