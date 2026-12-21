<h1 align="center">
  Variamos Projects Microservice
</h1>

## Description
```
Microservice that allows to get Variamos projects.
```

## Building of the project
```
docker build --no-cache --progress plain -t vms_projects .\ 
```

### Project deployment
```
docker run -p 10000:10000 --rm --name vms_projects -t vms_projects
```
# API Documentation

This document outlines the available endpoints and their usage for the project's API.


### Token Generation
- **Endpoint**: `/token`
- **Method**: POST
- **Description**: Generates a token for user authentication.
- **Request Body**: `{"user_id": "uuid"}`
- **Response**: `{"access_token": "token", "token_type": "bearer"}`
- **Errors**: 400 (User not found), 401 (Invalid credentials)

### Save Project
- **Endpoint**: `/saveProject`
- **Method**: POST
- **Description**: Saves or updates a project in the database. A new project (`id: null`) may be created by any signed-in user; an existing one is updated by its owner or an `editor` only (403 for a `viewer` or a member without a role). The same rule holds for `/updateProjectName` and `/addConfiguration`.
- **Headers**: `Authorization: Bearer <token>`
- **Request Body**: `{"project_dict": {}, "template": boolean}`
- **Response**: 200 (Project saved successfully)
- **Errors**: 404 (Project not found), 500 (Internal server error)

### Get Projects
- **Endpoint**: `/getProjects`
- **Method**: GET
- **Description**: Retrieves all projects associated with the authenticated user.
- **Headers**: `Authorization: Bearer <token>`
- **Response**: `{"projects": [{"id": "uuid", "name": "Project Name"}]}`
- **Errors**: 500 (Internal server error)

### Get Specific Project
- **Endpoint**: `/getProject`
- **Method**: GET
- **Description**: Fetches a specific project by its ID.
- **Query Parameters**: `project_id`
- **Headers**: `Authorization: Bearer <token>`
- **Response**: `{"project": {}}`
- **Errors**: 404 (Project not found), 500 (Internal server error)

### Share Project
- **Endpoint**: `/shareProject`
- **Method**: POST
- **Description**: Shares a project with another user, or changes the role of a member. Only the owner of the project may share it; the same rule holds for `/removeCollaborator` and `/changeUserRole`. The owner cannot be removed or given another role.
- **Headers**: `Authorization: Bearer <token>`
- **Request Body**: `{"user_email": "string", "project_id": "uuid", "user_role": "editor" | "viewer"}`
- **Response**: `{"message": "Project shared successfully", "data": {...}}`
- **Errors**: 400 (the owner's own address), 403 (not the owner of the project), 404 (User or project not found, or project deleted by the administration), 422 (another role)

### Update Project Name
- **Endpoint**: `/updateProjectName`
- **Method**: PUT
- **Description**: Updates the name of a project.
- **Query Parameters**: `project_id`, `new_name`
- **Headers**: `Authorization: Bearer <token>`
- **Response**: `{"message": "Project name updated successfully"}`
- **Errors**: 404 (Project not found), 500 (Internal server error)

### Delete Project
- **Endpoint**: `/deleteProject`
- **Method**: DELETE
- **Description**: Deletes a project by ID.
- **Query Parameters**: `project_id`
- **Headers**: `Authorization: Bearer <token>`
- **Response**: `{"message": "Project deleted successfully"}`
- **Errors**: 404 (Project not found), 500 (Internal server error)

### Add Configuration
- **Endpoint**: `/addConfiguration`
- **Method**: POST
- **Description**: Adds a new configuration to a project.
- **Headers**: `Authorization: Bearer <token>`
- **Request Body**: `{"project_id": "uuid", "config_input": {"project_json": {}, "id_feature_model": "uuid", "config_name": "string"}}`
- **Response**: `{"transactionId": "1", "message": "Configuration added successfully"}`
- **Errors**: 404 (Project not found), 500 (Internal server error)

### Delete Configuration
- **Endpoint**: `/deleteConfiguration`
- **Method**: DELETE
- **Description**: Deletes a configuration from a project. For the owner of the project or an `editor` only.
- **Headers**: `Authorization: Bearer <token>`
- **Request Body**: `{"project_id": "uuid", "model_id": "uuid", "configuration_id": "uuid"}`
- **Response**: `{"transactionId": "1", "message": "Configuration deleted successfully"}`
- **Errors**: 403 (not the owner or an editor), 404 (Configuration or project not found), 500 (Internal server error)

### Get Configuration
- **Endpoint**: `/getAllConfigurations`
- **Method**: GET
- **Description**: Retrieves the configurations of a model, for whoever may open the project (see below).
- **Query Parameters**: `project_id`: `uuid`,`model_id`: `uuid`
- **Headers**: `Authorization: Bearer <token>`
- **Response**: `{"transactionId": "1", "message": "Configuration retrieved successfully", "data": {}}`
- **Errors**: 403 (cannot open the project), 404 (Model or project not found), 500 (Internal server error)

### Get Configuration
- **Endpoint**: `/getConfiguration`
- **Method**: GET
- **Description**: Retrieves a specific configuration by ID from a project.
- **Query Parameters**: `project_id`: `uuid`,`configuration_id`: `uuid`
- **Headers**: `Authorization: Bearer <token>`
- **Response**: `{"transactionId": "1", "message": "Configuration retrieved successfully", "data": {}}`
- **Errors**: 404 (Configuration or project not found), 500 (Internal server error)

### Apply Configuration
- **Endpoint**: `/applyConfiguration`
- **Method**: POST
- **Description**: Applies a specified configuration to a project and returns the result; nothing is written. For whoever may open the project (see below).
- **Headers**: `Authorization: Bearer <token>`
- **Request Body**: `{"project_id": "uuid", "configuration_id": "uuid"}`
- **Response**: `{"transactionId": "1", "message": "Configuration applied successfully", "data": {}}`
- **Errors**: 403 (cannot open the project), 404 (Configuration or project not found), 500 (Internal server error)

### Who may read and change a project
- **Open** a project (`/getProject`), read its configurations and its annotations: its owner, a member, a holder of `admin::projects::query`, or anyone for a template project (without its private models).
- **Read** its history, its conflicts and its members (`/usersProject`): its owner or a member (403 otherwise).
- **Change** it (save, rename, configurations, history, annotations, conflicts and votes): its owner or an `editor`. A `viewer`, or a member without a role, only reads (403).
- **Share** it, remove a member or change a role: its owner only. **Delete** it: its owner only.
- A project deleted by the administration is not found (404) by every route.
