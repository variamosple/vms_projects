import logging
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy import DateTime, select, and_, exists, cast, String
from sqlalchemy.sql import func
from datetime import datetime, timedelta
from .modelDB import Model, User, Project, user_project_association, ProjectHistory, ProjectAnnotation, ProjectConflict, ProjectConflictChange, ProjectConflictVote, ModelConfiguration
from fastapi.responses import JSONResponse
from ..utils.configurationManager import manage_configurations
from ..utils.project_version import (
    db_dialect_name,
    format_project_date,
    next_project_date,
    normalize_utc,
    parse_expected_date,
)
from copy import deepcopy
from collections import defaultdict
from collections import Counter

logger = logging.getLogger(__name__)

class UserDao:
    def __init__(self, db: Session):
        self.db = db

    def get_projects(self, user_id: str):
        # Primero, busquemos todos los project_ids asociados al user_id
        stmt = select(user_project_association.c.project_id, user_project_association.c.role).where(user_project_association.c.user_id == user_id)
        result = self.db.execute(stmt).fetchall()

        project_roles = [{"project_id": row.project_id, "role": row.role} for row in result]
        project_ids = [row["project_id"] for row in project_roles]
    
        # A project deleted by the administration is no longer listed
        projects = self.db.query(Project).filter(
            Project.id.in_(project_ids), Project.is_deleted.isnot(True)
        ).all()
    
        records = []
        for project in projects:
            role = next((pr["role"] for pr in project_roles if pr["project_id"] == project.id), None)
            records.append({"id":  project.id, "owner_id": project.owner_id , "name": project.name, "template": project.template, "description": project.description, "source": project.source, "author": project.author, "date": project.date, "role":role, "is_collaborative": project.is_collaborative})
        
        self.db.close()
        return {"transactionId": "1", "message": "Ok", "data": { "projects": records}}

    def get_by_username(self, username: str):
        user = self.db.query(User).filter(User.user == username).first()
        self.db.close()
        return user

    def get_by_email(self, email: str):
        user = self.db.query(User).filter(User.email == email).first()
        self.db.close()
        return user

class ProjectDao:
    def __init__(self, db: Session):
        self.db = db

    def _extract_models(self, project_json: dict):
        project = deepcopy(project_json)
        models = []

        for product_line in project.get("productLines", []):
            product_line_id = product_line["id"]

            for engineering_type in (
                "domainEngineering",
                "applicationEngineering",
                "scope",
            ):
                engineering = product_line.get(engineering_type)

                if not engineering:
                    continue

                extracted_models = []

                for model in engineering.get("models", []):
                    extracted_models.append({
                        "id": model["id"],
                        "project_id": None,
                        "product_line_id": product_line_id,
                        "engineering_type": engineering_type,
                        "language_id": model["languageId"],
                        "name": model.get("name"),
                        "type": model.get("type"),
                        "description": model.get("description"),
                        "author": model.get("author"),
                        "source": model.get("source"),
                        "model": model,
                    })

                models.extend(extracted_models)
                engineering["models"] = []

        return project, models
    
        
    def _rebuild_project(self, project_json, models):
        project = deepcopy(project_json)

        index = defaultdict(list)
    
        for model in models:
            model_json = deepcopy(model.model)

            model_json["id"] = model.id
            model_json["projectId"] = model.project_id
            model_json["productLineId"] = model.product_line_id
            model_json["engineeringType"] = model.engineering_type
            model_json["name"] = model.name
            model_json["type"] = model.type
            model_json["description"] = model.description
            model_json["author"] = model.author
            model_json["source"] = model.source
            model_json["languageId"] = model.language_id

            index[(model.product_line_id, model.engineering_type)].append(model_json)

        for product_line in project.get("productLines", []):
            for engineering_type in (
                "scope",
                "domainEngineering",
                "applicationEngineering",
            ):
                engineering = product_line.setdefault(engineering_type, {})

                engineering["models"] = index.get(
                    (product_line["id"], engineering_type),
                    []
                )

        return project

    def _extract_configurations(self, configuration_json):
        configurations = []

        if not configuration_json:
            return configurations

        model_configs = configuration_json.get("modelConfigurations",{})
        for model_id, configs in model_configs.items():
            for config in configs:
                configurations.append({
                    "id": config["id"],
                    "model_id": model_id,
                    "name": config["name"],
                    "configuration": config,
                })
        return configurations

    def _rebuild_configurations(self, configurations):
        model_configs = defaultdict(list)

        for config in configurations:
            configuration = deepcopy(config.configuration)
            configuration["id"] = config.id
            configuration["name"] = config.name
            model_configs[config.model_id].append(configuration)

        return {"modelConfigurations": dict(model_configs)}
    
    def _save_models(self, project_id: str, models: list):
        for model in models:
            self.db.add(
                Model(
                    id=model["id"],
                    project_id=project_id,
                    product_line_id=model["product_line_id"],
                    engineering_type=model["engineering_type"],
                    language_id=model["language_id"],
                    name=model["name"],
                    type=model["type"],
                    model=model["model"],
                )
            )

    def _sync_models(self, project_id: str, models: list):
        """Align the stored models of a project with the models sent.

        Deleting every model and inserting them again also deleted their
        configurations (ON DELETE CASCADE in the database) and reset the
        columns the request does not carry (is_deleted, model_level,
        is_public, description, author, source). Only the models missing
        from the request are deleted now; the others are updated in place.
        """
        incoming_ids = [model["id"] for model in models]

        # A model deleted by the administration is not sent to the editor
        # (get_by_id): it is never in the request, and must stay in the
        # database so that it can be restored.
        self.db.query(Model).filter(
            Model.project_id == project_id,
            Model.id.not_in(incoming_ids),
            Model.is_deleted.is_(False),
        ).delete(synchronize_session=False)

        existing = {
            model.id: model
            for model in self.db.query(Model).filter(Model.project_id == project_id)
        }

        new_models = []
        for model in models:
            stored = existing.get(model["id"])
            if stored is None:
                new_models.append(model)
                continue
            stored.product_line_id = model["product_line_id"]
            stored.engineering_type = model["engineering_type"]
            stored.language_id = model["language_id"]
            stored.name = model["name"]
            stored.type = model["type"]
            stored.model = model["model"]

        self._save_models(project_id, new_models)

    def _is_member(self, project, user_id: str) -> bool:
        if project.owner_id == user_id:
            return True
        return self.db.query(user_project_association).filter(
            and_(
                user_project_association.c.project_id == project.id,
                user_project_association.c.user_id == user_id,
            )
        ).first() is not None

    # The roles of user_project that may change a project. A viewer, and a
    # member without a role (NULL or empty), only open it.
    WRITER_ROLES = ("owner", "editor")

    def _is_writer(self, project, user_id: str) -> bool:
        if project.owner_id == user_id:
            return True
        return self.db.query(user_project_association).filter(
            and_(
                user_project_association.c.project_id == project.id,
                user_project_association.c.user_id == user_id,
                user_project_association.c.role.in_(self.WRITER_ROLES),
            )
        ).first() is not None

    def _require_member(self, project_id: str, user_id: str, owner_only: bool = False,
                        writer: bool = False):
        """The project a request may change: 404 when it does not exist or
        was deleted by the administration, 403 when the user is not its owner
        or a member (the owner only when owner_only is set, the owner or an
        editor when writer is set). The session is closed before an error."""
        project = self.db.query(Project).filter(Project.id == project_id).first()
        # A project deleted by the administration is not found, as when it is
        # opened: an editor still open on it can no longer save it.
        if not project or project.is_deleted:
            self.db.close()
            raise HTTPException(status_code=404, detail="Project not found")
        if owner_only:
            allowed = project.owner_id == user_id
        elif writer:
            allowed = self._is_writer(project, user_id)
        else:
            allowed = self._is_member(project, user_id)
        if not allowed:
            self.db.close()
            raise HTTPException(status_code=403, detail="Access denied to this project")
        return project

    def _require_reader(self, project_id: str, user_id: str, is_admin: bool = False):
        """The project a request may read, as when it is opened (get_by_id):
        its owner, a member, an administrator, or anyone for a template
        project. 404 when it does not exist or was deleted, 403 otherwise.
        Also tells whether the reader may see the private models."""
        project = self.db.query(Project).filter(Project.id == project_id).first()
        if not project or project.is_deleted:
            self.db.close()
            raise HTTPException(status_code=404, detail="Project not found")
        is_member = self._is_member(project, user_id)
        if not (is_member or is_admin or project.template):
            self.db.close()
            raise HTTPException(status_code=403, detail="Access denied to this project")
        return project, is_member or is_admin

    def _readable_model(self, project_id: str, model_id: str, can_see_private: bool):
        """A model of the project its reader may see: 404 for a deleted
        model, or a private one when the reader is not a member."""
        model = (
            self.db.query(Model)
            .filter(Model.project_id == project_id, Model.id == model_id)
            .first()
        )
        if not model or not self._visible_models([model], can_see_private):
            self.db.close()
            raise HTTPException(status_code=404, detail="Model not found")
        return model

    @staticmethod
    def _visible_models(models, can_see_private: bool):
        """The models a reader may receive: never a deleted one, and a
        private one only for a member of the project or an administrator."""
        return [
            model for model in models
            if not model.is_deleted and (model.is_public or can_see_private)
        ]

    def get_by_id(self, user_id: str, project_id: str, is_admin: bool = False):
        """A project for its owner, a member or an administrator. A template
        project is open to every signed-in user, without its private models.
        A deleted project is not found."""
        project = (
            self.db.query(Project)
            .options(
                selectinload(Project.models).selectinload(Model.configurations)
            )
            .filter(Project.id == project_id)
            .first()
        )

        # A project deleted by the administration opens for nobody: it is
        # restored from the administration, not from the editor.
        if not project or project.is_deleted:
            self.db.close()
            raise HTTPException(status_code=404, detail="Project not found")

        is_member = self._is_member(project, user_id)
        if not (is_member or is_admin or project.template):
            self.db.close()
            raise HTTPException(status_code=403, detail="Access denied to this project")

        models = self._visible_models(project.models, is_member or is_admin)
        for model in models:
            _ = list(model.configurations)

        role = None
        collaborators = []

        if not project.template:
            try:
                role_data = self.get_user_role(project_id, user_id)
                role = role_data["data"]["role"]
            except HTTPException as e:
                if e.status_code != 404:
                    raise e

            # The members are listed to a member only (get_users refuses
            # the others, and closes the session when it does)
            if is_member:
                try:
                    collaborators_data = self.get_users(project_id, user_id)
                    collaborators = collaborators_data["data"]["users"]
                except Exception:
                    collaborators = []

        all_configurations = []

        for model in models:
            all_configurations.extend(model.configurations)

        project_data = {
            "id": project.id,
            "name": project.name,
            "owner_id": project.owner_id,
            "project": self._rebuild_project(project.project, models),
            "template": project.template,
            "description": project.description,
            "source": project.source,
            "author": project.author,
            "date": format_project_date(project.date),
            "configuration": self._rebuild_configurations(all_configurations),
            "is_collaborative": project.is_collaborative,
            "role": role,
            "collaborators": collaborators,
        }
        try:
            self.db.close()
        except Exception:
            pass

        return {
            "transactionId": "1",
            "message": "Ok",
            "data": {
                "project": project_data
            }
        }

    def apply_configuration(self, project_id: str, model_id: str, configuration_id: str,
                            user_id: str, is_admin: bool = False):
        """A configuration applied to a model, for a reader of the project.
        Nothing is written."""
        project, can_see_private = self._require_reader(project_id, user_id, is_admin)
        model = self._readable_model(project_id, model_id, can_see_private)
        configuration = (
            self.db.query(ModelConfiguration)
            .filter(
                ModelConfiguration.id == configuration_id,
                ModelConfiguration.model_id == model_id
            )
            .first()
        )
        if not configuration:
            raise HTTPException(status_code=404, detail="Configuration not found")
        try:
            model_json = deepcopy(model.model)
            feature_values = {}
            for feature in configuration.configuration["features"]:
                for prop in feature.get("properties", []):
                    if "id" in prop and "value" in prop:
                        feature_values[prop["id"]] = prop["value"]

            for element in model_json.get("elements", []):
                for prop in element.get("properties", []):
                    if prop["id"] in feature_values:
                        prop["value"] = feature_values[prop["id"]]

            updated_model = deepcopy(model)
            updated_model.model = model_json
            project_json = self._rebuild_project(
                project.project, self._visible_models(project.models, can_see_private)
            )
            for product_line in project_json.get("productLines", []):
                if product_line["id"] != model.product_line_id:
                    continue
                engineering = product_line.get(model.engineering_type)
                if not engineering:
                    break
                for i, current_model in enumerate(engineering.get("models", [])):
                    if current_model["id"] == model.id:
                        engineering["models"][i] = model_json
                        break
                break
            return {"transactionId": "1", "message": "Configuration applied successfully", "data": project_json, }
        except Exception:
            # The error text can hold a SQL query and its values: log only.
            logger.exception("applyConfiguration failed for project %s", project_id)
            raise HTTPException(status_code=500, detail="The configuration could not be applied")

    def get_model_configurations(self, project_id: str, model_id: str, user_id: str,
                                 is_admin: bool = False):
        _, can_see_private = self._require_reader(project_id, user_id, is_admin)
        model = self._readable_model(project_id, model_id, can_see_private)

        configurations = self._rebuild_configurations(model.configurations)
        model_configs = configurations.get("modelConfigurations", {}).get(model_id, [])

        if not model_configs:
            return {"transactionId": "1", "message": "No configurations available for the specified model", "data": []}
        return {"transactionId": "1", "message": "Configurations retrieved successfully", "data": model_configs}

    def get_template_projects(self):
        projects = self.db.query(Project).filter(
            Project.template == True, Project.is_deleted.isnot(True)
        ).all()
        self.db.close()
        records = []
        for project in projects:
            records.append({"id":  project.id, "name": project.name, "template": project.template, "description": project.description, "source": project.source, "author": project.author, "date": project.date})
        return {"transactionId": "1", "message": "Ok", "data": { "projects": records}}

    def create_project(self, project_dict: dict, user_id: str):
        print("creando proyecto...")
        user = self.db.query(User).filter(User.id == user_id).first()
        if not user:
            self.db.close()
            raise Exception("El usuario no existe")

        is_template_flag = project_dict.get("template", False)
        is_collab = False if is_template_flag else True

        project_json, extracted_models = self._extract_models(
            project_dict.get("project")
        )

        created_date = next_project_date(None, db_dialect_name(self.db))
        project = Project(
            id=str(uuid4()),
            owner_id=user_id,
            name=project_dict.get("name"),
            description=project_dict.get("description"),
            author=project_dict.get("author"),
            source=project_dict.get("source"),
            date=created_date,
            project=project_json,
            template=is_template_flag,
            is_collaborative=is_collab,
        )

        self.db.add(project)
        self.db.flush() 

        self._save_models(project.id, extracted_models)

        assoc = user_project_association.insert().values(
            user_id=user_id,
            project_id=project.id,
            role="owner"
        )
        self.db.execute(assoc)
        self.db.commit()
        print("proyecto creado")

        content = {
            "transactionId": "1",
            "message": "Project created successfully",
            "data": {
                "id": project.id,
                "date": format_project_date(created_date),
            },
        }
        self.db.close()
        return JSONResponse(content=content, status_code=200)

    @staticmethod
    def _conflict_exception(current_date) -> HTTPException:
        return HTTPException(
            status_code=409,
            detail={
                "code": "PROJECT_CONFLICT",
                "message": "The project was modified on the server since you last loaded or saved it.",
                "current_date": format_project_date(current_date),
            },
        )

    def update_project(self, project_dict: dict, user_id: str):
        user = self.db.query(User).filter(User.id == user_id).first()
        if not user:
            self.db.close()
            raise Exception("El usuario no existe")

        project_id = project_dict.get("id")
        project = self._require_member(project_id, user_id, writer=True)

        # Opt-in optimistic concurrency check: older clients that omit
        # expected_date keep the last-write-wins behavior, while aware clients
        # pass the last server date they loaded or saved.
        raw_expected_date = project_dict.get("expected_date")
        expected_utc = None
        if raw_expected_date is not None:
            try:
                expected_utc = parse_expected_date(raw_expected_date)
            except ValueError:
                self.db.close()
                raise HTTPException(
                    status_code=400,
                    detail="Invalid expected_date format",
                )

        current_db_date = project.date
        if expected_utc is not None:
            current_utc = (
                normalize_utc(current_db_date)
                if current_db_date is not None
                else None
            )
            if current_utc != expected_utc:
                self.db.close()
                raise self._conflict_exception(current_db_date)

        # Only the fields sent by the client are written: a missing key keeps
        # the stored value instead of becoming NULL.
        values = {
            field: project_dict[field]
            for field in ("name", "template", "description", "author", "source")
            if field in project_dict
        }
        extracted_models = None
        if "project" in project_dict:
            values["project"], extracted_models = self._extract_models(
                project_dict["project"]
            )
        new_date = next_project_date(current_db_date, db_dialect_name(self.db))
        values["date"] = new_date

        # Compare-and-swap at the database level so two simultaneous saves with
        # the same expected_date cannot both overwrite the row or its models.
        query = self.db.query(Project).filter(
            Project.id == project_id,
            Project.is_deleted.isnot(True),
        )
        if expected_utc is not None:
            query = query.filter(Project.date == current_db_date)

        updated = query.update(values, synchronize_session=False)
        if updated == 0:
            self.db.rollback()
            if expected_utc is not None:
                latest = self.db.query(Project).filter(Project.id == project_id).first()
                if not latest or latest.is_deleted:
                    self.db.close()
                    raise HTTPException(status_code=404, detail="Project not found")
                latest_date = latest.date
                self.db.close()
                raise self._conflict_exception(latest_date)
            self.db.close()
            raise HTTPException(status_code=404, detail="Project not found")

        if extracted_models is not None:
            self._sync_models(project_id, extracted_models)
        self.db.commit()

        content = {
            "transactionId": "1",
            "message": "Project updated successfully",
            "data": {
                "id": project_id,
                "date": format_project_date(new_date),
            },
        }
        self.db.close()
        return JSONResponse(content=content, status_code=200)

    def update_project_name(self, project_dict: dict, user_id: str):
        project = self._require_member(project_dict.get("id"), user_id, writer=True)
        project.name = project_dict.get("name")
        new_date = next_project_date(project.date, db_dialect_name(self.db))
        project.date = new_date
        self.db.commit()
        project_id = project.id
        self.db.close()
        content = {
            "transactionId": "1",
            "message": "Project name updated successfully",
            "data": {"id": project_id, "date": format_project_date(new_date)},
        }
        return JSONResponse(content=content, status_code=200)

    def add_configuration(self, project_id: str, project_json: dict, id_feature_model, config_name: str, user_id: str):
        self._require_member(project_id, user_id, writer=True)
        project = (
            self.db.query(Project)
            .options(
                selectinload(Project.models).selectinload(Model.configurations)
            )
            .filter(Project.id == project_id)
            .first()
        )        
        if not project:
            self.db.close()
            raise HTTPException(status_code=404, detail="Project not found")
        all_configurations = []
        for model in project.models:
            all_configurations.extend(model.configurations)

        configuration_json = self._rebuild_configurations(all_configurations)
        configuration_json = manage_configurations(
            project_json,
            id_feature_model,
            config_name,
            configuration_json
        )
        extracted_configs = self._extract_configurations(configuration_json)
        self.db.query(ModelConfiguration).filter(
            ModelConfiguration.model_id == id_feature_model
        ).delete()
        for config in extracted_configs:
            if config["model_id"] != id_feature_model:
                continue
            self.db.add(
                ModelConfiguration(
                    id=config["id"],
                    model_id=config["model_id"],
                    name=config["name"],
                    configuration=config["configuration"],
                )
            )
        self.db.commit()
        content = { "transactionId": "1", "message": "Project configuration updated successfully" }
        self.db.close()
        return JSONResponse(content=content, status_code=200)

    
    def delete_configuration_from_project(self, project_id: str, model_id: str,
                                          configuration_id: str, user_id: str):
        self._require_member(project_id, user_id, writer=True)
        model = (
            self.db.query(Model)
            .filter(
                Model.project_id == project_id,
                Model.id == model_id
            )
            .first()
        )
        if not model:
            raise HTTPException(status_code=404, detail="Model not found")
        configuration = (
            self.db.query(ModelConfiguration)
            .filter(
                ModelConfiguration.id == configuration_id,
                ModelConfiguration.model_id == model_id
            )
            .first()
        )
        if not configuration:
            raise HTTPException(status_code=404, detail="Configuration not found")
        self.db.delete(configuration)
        self.db.commit()
        content = { "transactionId": "1", "message": "Configuration deleted successfully" }
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def delete_project(self, project_dict: dict, user_id: str):
        project_id = project_dict.get("id")
        # Deleting is for the owner only: the editor offers it on the owned
        # projects alone.
        project = self._require_member(project_id, user_id, owner_only=True)
        self.db.execute(
            user_project_association.delete().where(
                user_project_association.c.project_id == project_id
            )
        )
        self.db.delete(project)
        self.db.commit()
        content = { "transactionId": "1", "message": "Project deleted successfully", "data": {"id": project_id} }
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def _require_collaborator(self, project, collaborator_id: str):
        """A member other than the owner, whose role the owner may change or
        whom the owner may remove: 400 for the owner, 404 for an account that
        is not a member."""
        if collaborator_id == project.owner_id:
            self.db.close()
            raise HTTPException(status_code=400, detail="The owner of the project cannot be removed or given another role")
        member = self.db.query(user_project_association).filter(
            and_(
                user_project_association.c.user_id == collaborator_id,
                user_project_association.c.project_id == project.id
            )
        ).first()
        if not member:
            self.db.close()
            raise HTTPException(status_code=404, detail="Collaborator not found in the project")

    def share_project(self, project_id: str, owner_id: str, user_email: str, role: str):
        """Only the owner shares a project, before the account is looked up:
        a non-owner learns nothing about the address it sends."""
        self._require_member(project_id, owner_id, owner_only=True)
        user = self.db.query(User).filter(User.email == user_email).first()
        if not user:
            self.db.close()
            raise HTTPException(status_code=404, detail="User not found")
        if user.id == owner_id:
            self.db.close()
            raise HTTPException(status_code=400, detail="The owner of the project cannot be removed or given another role")
        # Verificar ya está compartido con el usuario
        assoc_exists = self.db.execute(select(user_project_association)
                                       .where(and_(user_project_association.c.user_id == user.id,
                                                   user_project_association.c.project_id == project_id))).fetchone()
        if not assoc_exists:
            assoc = user_project_association.insert().values(user_id=user.id, project_id=project_id, role=role)
            self.db.execute(assoc)
        else:
            self.db.execute(user_project_association.update()
            .where(
                and_(
                    user_project_association.c.user_id == user.id,
                    user_project_association.c.project_id == project_id
                    )
                )
                .values(role=role)
            )

        self.db.commit()

        user_info = {
            "id": user.id,
            "username": user.user,
            "name": user.name,
            "email": user.email,
            "role": role
        }

        self.db.close()
        return JSONResponse(content={"message": "Project shared successfully", "data": user_info},
                            status_code=200)

    def get_users(self, project_id: str, requesting_user_id: str):
        # 403 for an account that is not a member, and not 500
        self._require_member(project_id, requesting_user_id)
        stmt = select(user_project_association.c.user_id, user_project_association.c.role).where(user_project_association.c.project_id == project_id)
        result = self.db.execute(stmt).fetchall()

        user_roles = {row.user_id: row.role for row in result}

        user_ids = list(user_roles.keys())
        users = self.db.query(User).filter(User.id.in_(user_ids)).all()
        users_list = [{"id": user.id, "username": user.user, "name": user.name, "email": user.email, "role": user_roles.get(user.id)} for user in users]
        self.db.close()
        return {"data": {"users": users_list}}

    def delete_collaborator(self, project_id: str, user_id: str, collaborator_id: str):
        project = self._require_member(project_id, user_id, owner_only=True)
        self._require_collaborator(project, collaborator_id)

        self.db.execute(user_project_association.delete().where(
            and_(
                user_project_association.c.user_id == collaborator_id,
                user_project_association.c.project_id == project_id
            )
        ))
        self.db.commit()
        self.db.close()
        return JSONResponse(content={"message": "Collaborator deleted successfully"},
                            status_code=200)

    def change_user_role(self, project_id: str, user_id: str, collaborator_id: str, role: str):
        project = self._require_member(project_id, user_id, owner_only=True)
        self._require_collaborator(project, collaborator_id)

        self.db.execute(user_project_association.update().where(
            and_(
                user_project_association.c.user_id == collaborator_id,
                user_project_association.c.project_id == project_id
            )
        ).values(role=role))
        self.db.commit()
        self.db.close()
        return JSONResponse(content={"message": "Collaborator role changed successfully"},
                            status_code=200)
        
    def change_project_collaborative(self, project_id: str , user_id:str):
        project = self.db.query(Project).filter(Project.id == project_id).first()
        if not project:
            self.db.close()
            raise Exception("El proyecto no existe")
        if project.owner_id != user_id:
            self.db.close()
            raise Exception("El usuario no es el propietario del proyecto")
        project.is_collaborative = not project.is_collaborative
        self.db.commit()
        collaborative_state = project.is_collaborative
        self.db.close()
        return JSONResponse(content={"message": "Project collaborative status changed successfully", "data": {"collaborativeState": collaborative_state}},
                            status_code=200)
    
    def get_user_role(self, project_id: str, user_id: str):
        stmt = select(user_project_association.c.role).where(
            and_(
                user_project_association.c.project_id == project_id,
                user_project_association.c.user_id == user_id
            )
        )
        result = self.db.execute(stmt).fetchone()
        if result:
            role = result.role
            return {"message": "Role retrieved successfully", "data": {"role": role}}
        else:
            raise HTTPException(status_code=404, detail="Role not found")
        
    def create_history(self, history_data: dict, user_id: str):
        user = self.db.query(User).filter(User.id == user_id).first()
        if not user:
            self.db.close()
            raise Exception("El usuario no existe")
        
        required_fields = ["projectId", "modelId", "actionType", "entityType", "entityId", "entityName"]
        missing_fields = [f for f in required_fields if not history_data.get(f)]
        if missing_fields:   
           self.db.close()
           raise HTTPException(status_code=400, detail=f"Missing required fields: {', '.join(missing_fields)}")

        project_id = history_data.get("projectId")
        # Writing in the history of a project: its owner or an editor
        self._require_member(project_id, user_id, writer=True)

        history = ProjectHistory(id=str(uuid4()), project_id=project_id, model_id=history_data.get("modelId"), user_id=user.id, action_type=history_data.get("actionType"), 
                                 entity_type=history_data.get("entityType"), entity_id=history_data.get("entityId"), entity_name=history_data.get("entityName"), old_value=history_data.get("oldValue"), new_value=history_data.get("newValue"), description=history_data.get("description"), created_at=datetime.now())
        self.db.add(history)
        self.db.commit()
        content = {"transactionId": "1", "message": "History event registered successfully", "data": {"id": str(history.id), "userName": user.name, "createdAt": history.created_at.isoformat() if history.created_at else None}}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def get_history(self, project_id: str, user_id: str):
        self._require_member(project_id, user_id)

        records = (self.db.query(ProjectHistory).filter(ProjectHistory.project_id == project_id).order_by(ProjectHistory.created_at.desc()).all())
        records_list = []
        for history in records:
            records_list.append({"id": str(history.id), "projectId": history.project_id, "modelId": history.model_id, "userId": history.user_id, "userName": history.user_ref.name if history.user_ref else None, "actionType": history.action_type, "entityType": history.entity_type, "entityId": history.entity_id, "entityName": history.entity_name, "oldValue": history.old_value, "newValue": history.new_value, "description": history.description, "createdAt": history.created_at.isoformat() if history.created_at else None})
        content = {"transactionId": "1", "message": "History retrieved successfully", "data": records_list}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def create_annotation(self, annotation_data: dict, user_id: str):
        user = self.db.query(User).filter(User.id == user_id).first()
        if not user:  
            self.db.close()
            raise Exception("El usuario no existe")
        project_id = annotation_data.get("projectId")
        model_id = annotation_data.get("modelId")
        if not project_id or not model_id:
            self.db.close()
            raise HTTPException(status_code=400, detail="Missing required fields: projectId, modelId")
        # Annotating a project: its owner or an editor
        self._require_member(project_id, user_id, writer=True)
        # A model not saved yet has no row; a saved one belongs to the project
        model = self.db.query(Model).filter(Model.id == model_id).first()
        if model is not None and model.project_id != project_id:
            self.db.close()
            raise HTTPException(status_code=404, detail="Model not found")
        annotation = ProjectAnnotation(id=str(uuid4()), project_id=annotation_data.get("projectId"), model_id=annotation_data.get("modelId"), user_id=user.id, 
                                       annotation=annotation_data.get("annotation"), is_resolved=False, created_at=datetime.now(), updated_at=datetime.now())
        self.db.add(annotation)
        self.db.commit()
        content = { "transactionId": "1", "message": "Annotation created successfully", "data": {"id": annotation.id, "userName": user.name, "userId": annotation.user_id, "createdAt": annotation.created_at.isoformat()}}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def get_annotations(self, model_id: str, user_id: str, is_admin: bool = False):
        # The project comes from the model, or from its annotations when the
        # model is not saved yet; its readers are those who may open it.
        model = self.db.query(Model).filter(Model.id == model_id).first()
        first = None if model else (
            self.db.query(ProjectAnnotation)
            .filter(ProjectAnnotation.model_id == model_id)
            .order_by(ProjectAnnotation.created_at)
            .first()
        )
        project_id = model.project_id if model else (first.project_id if first else None)
        if project_id is None:
            self.db.close()
            return JSONResponse(content={"transactionId": "1", "message": "Annotations retrieved successfully", "data": []}, status_code=200)
        _, can_see_private = self._require_reader(project_id, user_id, is_admin)
        if model is not None and not self._visible_models([model], can_see_private):
            self.db.close()
            raise HTTPException(status_code=404, detail="Model not found")
        records = (self.db.query(ProjectAnnotation).filter(ProjectAnnotation.model_id == model_id, ProjectAnnotation.project_id == project_id).order_by(ProjectAnnotation.created_at.desc()).all())
        annotations = []
        for annotation in records:   
            annotations.append({"id": annotation.id, "projectId": annotation.project_id, "modelId": annotation.model_id, "userId": annotation.user_id, "userName": annotation.user_ref.name if annotation.user_ref else None, "isResolved": annotation.is_resolved, "createdAt": annotation.created_at.isoformat() if annotation.created_at else None, "updatedAt": annotation.updated_at.isoformat() if annotation.updated_at else None})
        content = {"transactionId": "1", "message": "Annotations retrieved successfully", "data": annotations}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def delete_annotation(self, annotation_id: str, user_id: str):
        annotation = (self.db.query(ProjectAnnotation).filter(ProjectAnnotation.id == annotation_id).first())
        if not annotation:
            self.db.close()
            raise HTTPException(status_code=404, detail="Annotation not found")
        self._require_member(annotation.project_id, user_id, writer=True)
        self.db.delete(annotation)
        self.db.commit()
        content = {"transactionId": "1", "message": "Annotation deleted successfully", "data": {"id": annotation_id}}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def resolve_annotation(self, annotation_id: str, user_id: str):
        annotation = (self.db.query(ProjectAnnotation).filter(ProjectAnnotation.id == annotation_id).first())
        if not annotation:
            self.db.close()
            raise HTTPException(status_code=404, detail="Annotation not found")
        self._require_member(annotation.project_id, user_id, writer=True)
        annotation.is_resolved = True
        annotation.updated_at = datetime.now()
        self.db.commit()
        content = {"transactionId": "1","message": "Annotation resolved successfully"}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def unresolve_annotation(self, annotation_id: str, user_id: str):
        annotation = (self.db.query(ProjectAnnotation).filter(ProjectAnnotation.id == annotation_id).first())
        if not annotation:
            self.db.close()
            raise HTTPException(status_code=404, detail="Annotation not found")
        self._require_member(annotation.project_id, user_id, writer=True)
        annotation.is_resolved = False
        annotation.updated_at = datetime.now()
        self.db.commit()
        content = {"transactionId": "1", "message": "Annotation marked as active successfully", "data": { "id": annotation.id, "isResolved": annotation.is_resolved, "updatedAt": annotation.updated_at.isoformat()}}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def update_annotation(self, annotation_id: str, annotation_data: dict, user_id: str):
        annotation_record = (self.db.query(ProjectAnnotation).filter(ProjectAnnotation.id == annotation_id).first())
        if not annotation_record:
            self.db.close()
            raise HTTPException(status_code=404, detail="Annotation not found")
        self._require_member(annotation_record.project_id, user_id, writer=True)
        annotation_record.annotation = annotation_data.get("annotation")
        annotation_record.updated_at = datetime.now()
        flag_modified(annotation_record, "annotation")
        self.db.commit()
        content = {"transactionId": "1", "message": "Annotation updated successfully", "data": {"id": annotation_record.id, "annotation": annotation_record.annotation, "updatedAt": annotation_record.updated_at.isoformat() if annotation_record.updated_at else None}}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def create_conflict(self, conflict_data: dict, user_id: str):
        required_fields = ["projectId", "modelId", "entityType", "entityId", "conflictType", "conflictingFields"]
        missing_fields = [f for f in required_fields if not conflict_data.get(f)]
        if missing_fields:
            self.db.close()
            raise HTTPException(status_code=400, detail=f"Missing required fields: {', '.join(missing_fields)}")

        project_id = conflict_data.get("projectId")
        model_id = conflict_data.get("modelId")
        entity_id = conflict_data.get("entityId")

        # Proposing a change: the owner or an editor of the project
        project = self._require_member(project_id, user_id, writer=True)

        # A proposal recorded for another account (remoteUserId): that account
        # must also be able to change the project (PRJ-07)
        remote_user_id = conflict_data.get("remoteUserId")
        if remote_user_id and remote_user_id != user_id and not self._is_writer(project, remote_user_id):
            self.db.close()
            raise HTTPException(status_code=403, detail="The other account cannot change this project")

        conflict = (self.db.query(ProjectConflict).filter(ProjectConflict.model_id == model_id, ProjectConflict.entity_id == entity_id, ProjectConflict.status == "pending").first())
        CONFLICT_EXPIRATION = timedelta(days=1)
        
        if conflict is None:
            now = datetime.now()
            conflict = ProjectConflict(id=str(uuid4()), project_id=project_id, model_id=model_id, entity_type=conflict_data.get("entityType"), entity_id=entity_id, entity_name=conflict_data.get("entityName"), conflict_type=conflict_data.get("conflictType"), status="pending", base_value=conflict_data.get("baseValue"), conflicting_fields=conflict_data.get("conflictingFields", []), created_at=now , expires_at=now + CONFLICT_EXPIRATION )
            self.db.add(conflict)
            self.db.flush()
        else:
            existing_fields = set(conflict.conflicting_fields or [])
            new_fields = set(conflict_data.get("conflictingFields") or [])
            merged_fields = list(existing_fields | new_fields)
            if merged_fields != (conflict.conflicting_fields or []):
                conflict.conflicting_fields = merged_fields
                flag_modified(conflict, "conflicting_fields")

        proposed_value = conflict_data.get("proposedValue")
        operation = conflict_data.get("operation")
        if proposed_value is not None and operation is not None:
            existing_change = self.db.query(ProjectConflictChange).filter(and_(ProjectConflictChange.conflict_id == conflict.id, ProjectConflictChange.user_id == user_id)).first()
            if existing_change:
                existing_change.proposed_value = proposed_value
                existing_change.operation = operation
                flag_modified(existing_change, "proposed_value")
                flag_modified(existing_change, "operation")
            else:
                self.db.add(ProjectConflictChange(id=str(uuid4()), conflict_id=conflict.id, user_id=user_id, proposed_value=proposed_value, operation=operation, created_at=datetime.now()))
                
        remote_value = conflict_data.get("remoteProposedValue")
        remote_operation = conflict_data.get("remoteOperation")

        if remote_user_id and remote_user_id != user_id and remote_value is not None and remote_operation is not None:
            existing_remote_change = self.db.query(ProjectConflictChange).filter(and_(ProjectConflictChange.conflict_id == conflict.id, ProjectConflictChange.user_id == remote_user_id)).first()
            if existing_remote_change:
                existing_remote_change.proposed_value = remote_value
                existing_remote_change.operation = remote_operation
                flag_modified(existing_remote_change, "proposed_value")
                flag_modified(existing_remote_change, "operation")
            else:
                self.db.add(ProjectConflictChange(id=str(uuid4()), conflict_id=conflict.id, user_id=remote_user_id, proposed_value=remote_value, operation=remote_operation, created_at=datetime.now()))
        

        self.db.commit()

        content = {"transactionId": "1", "message": "Conflict registered successfully", "data": { "id": conflict.id, "projectId": conflict.project_id, "modelId": conflict.model_id, "entityType": conflict.entity_type, "entityId": conflict.entity_id, "entityName": conflict.entity_name, "conflictType": conflict.conflict_type, "status": conflict.status, "baseValue": conflict.base_value, "conflictingFields": conflict.conflicting_fields, "createdAt": conflict.created_at.isoformat() if conflict.created_at else None, "expiresAt": conflict.expires_at.isoformat() if conflict.expires_at else None}}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def add_conflict_change(self, conflict_id: str, user_id: str, proposed_value: dict, operation: dict):
        conflict = self.db.query(ProjectConflict).filter(ProjectConflict.id == conflict_id).first()
        if not conflict:
            self.db.close()
            raise HTTPException(status_code=404, detail="Conflict not found")

        self._require_member(conflict.project_id, user_id, writer=True)

        if conflict.status == "resolved":
            self.db.close()
            raise HTTPException(status_code=409, detail="Conflict has already been resolved")

        existing = self.db.query(ProjectConflictChange).filter(and_(ProjectConflictChange.conflict_id == conflict_id, ProjectConflictChange.user_id == user_id,)).first()
        if existing:
            existing.proposed_value = proposed_value
            existing.operation = operation
            flag_modified(existing, "proposed_value")
            flag_modified(existing, "operation")
            change = existing
        else:
            change = ProjectConflictChange(id=str(uuid4()), conflict_id=conflict_id, user_id=user_id, proposed_value=proposed_value, operation=operation, created_at=datetime.now())
            self.db.add(change)
        
        self.db.commit()
        user = self.db.query(User).filter(User.id == user_id).first()
        content = {"transactionId": "1", "message": "Proposal registered successfully","data": {"id": change.id, "conflictId": change.conflict_id, "userId": change.user_id, "userName": user.name if user else None, "proposedValue": change.proposed_value, "createdAt": change.created_at.isoformat() if change.created_at else None},}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def vote_conflict(self, conflict_id: str, user_id: str, field_name: str, change_id: str):
        conflict = (self.db.query(ProjectConflict).options(selectinload(ProjectConflict.changes), selectinload(ProjectConflict.votes)).filter(ProjectConflict.id == conflict_id).first())
        if not conflict:
            self.db.close()
            raise HTTPException(status_code=404, detail="Conflict not found")

        # Voting: the owner or an editor; a viewer, or a member without a
        # role, is refused (and is not counted below)
        self._require_member(conflict.project_id, user_id, writer=True)

        if conflict.status == "resolved":
            self.db.close()
            raise HTTPException(status_code=409, detail="Conflict has already been resolved")

        if field_name not in (conflict.conflicting_fields or []):
            self.db.close()
            raise HTTPException(status_code=400, detail=f"'{field_name}' is not a conflicting field for this conflict")

        change = self.db.query(ProjectConflictChange).filter(and_(ProjectConflictChange.id == change_id, ProjectConflictChange.conflict_id == conflict_id)).first()
        if not change:
            self.db.close()
            raise HTTPException(status_code=404, detail="Proposal not found for this conflict")

        existing_vote = self.db.query(ProjectConflictVote).filter(and_(ProjectConflictVote.conflict_id == conflict_id, ProjectConflictVote.field_name == field_name, ProjectConflictVote.voter_user_id == user_id)).first()
        if existing_vote:
            existing_vote.change_id = change_id
            existing_vote.updated_at = datetime.now()
            vote = existing_vote
        else:
            vote = ProjectConflictVote(id=str(uuid4()), conflict_id=conflict_id, field_name=field_name, voter_user_id=user_id, change_id=change_id, created_at=datetime.now())
            self.db.add(vote)

        self.db.commit()

        self.db.refresh(conflict)
        fields = conflict.conflicting_fields or []

        if fields:
            member_count = (self.db.query(user_project_association).filter(user_project_association.c.project_id == conflict.project_id, user_project_association.c.role.in_(self.WRITER_ROLES)).count())

            if member_count > 0:
                votes_by_field = defaultdict(set)
                for v in conflict.votes:
                    votes_by_field[v.field_name].add(v.voter_user_id)
                all_fields_fully_voted = all(len(votes_by_field.get(f, set())) >= member_count for f in fields)

                if all_fields_fully_voted:
                    conflict.status = "resolved"
                    conflict.resolution_type = "merge"
                    conflict.resolved_value = self._tally_conflict_votes(conflict)
                    conflict.resolved_at = datetime.now()
                    self.db.commit()

        content = {"transactionId": "1", "message": "Vote registered successfully", "data": {"id": vote.id, "conflictId": vote.conflict_id, "fieldName": vote.field_name, "voterUserId": vote.voter_user_id, "changeId": vote.change_id}}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def get_conflicts(self, project_id: str, user_id: str, model_id: str = None):
        self._require_member(project_id, user_id)

        query = (self.db.query(ProjectConflict).options(selectinload(ProjectConflict.changes).selectinload(ProjectConflictChange.user_ref), selectinload(ProjectConflict.votes)).filter(ProjectConflict.project_id == project_id))
        if model_id:  
            query = query.filter(ProjectConflict.model_id == model_id)

        records = query.order_by(ProjectConflict.created_at.desc()).all()

        conflicts = []
        for conflict in records:
            changes = [{"id": change.id, "userId": change.user_id, "userName": change.user_ref.name if change.user_ref else None, "proposedValue": change.proposed_value, "createdAt": change.created_at.isoformat() if change.created_at else None} for change in conflict.changes]
            votes = [{"fieldName": vote.field_name, "voterUserId": vote.voter_user_id, "changeId": vote.change_id} for vote in conflict.votes]
            conflicts.append({"id": conflict.id, "projectId": conflict.project_id, "modelId": conflict.model_id, "entityType": conflict.entity_type, "entityId": conflict.entity_id, "entityName": conflict.entity_name, "conflictType": conflict.conflict_type, "status": conflict.status, "baseValue": conflict.base_value, "conflictingFields": conflict.conflicting_fields, "changes": changes, "votes": votes, "resolvedValue": conflict.resolved_value, "resolutionType": conflict.resolution_type, "createdAt": conflict.created_at.isoformat() if conflict.created_at else None, "expiresAt": conflict.expires_at.isoformat() if conflict.expires_at else None, "resolvedAt": conflict.resolved_at.isoformat() if conflict.resolved_at else None})

        content = {"transactionId": "1", "message": "Conflicts retrieved successfully", "data": conflicts}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def _tally_conflict_votes(self, conflict) -> dict:
        changes_by_id = {c.id: c for c in conflict.changes}
        votes_by_field = defaultdict(list)
        for vote in conflict.votes:
            votes_by_field[vote.field_name].append(vote.change_id)

        base_value = conflict.base_value or {}
        resolved_value = {}

        for field_name in conflict.conflicting_fields or []:
            field_votes = votes_by_field.get(field_name, [])
            if not field_votes:
                resolved_value[field_name] = base_value.get(field_name)
                continue

            tally = Counter(field_votes)
            max_votes = max(tally.values())
            tied = [cid for cid, count in tally.items() if count == max_votes]

            if len(tied) > 1:
                resolved_value[field_name] = base_value.get(field_name)
                continue

            winning = changes_by_id.get(tied[0])
            if not winning or field_name not in (winning.proposed_value or {}):
                resolved_value[field_name] = base_value.get(field_name)
                continue

            resolved_value[field_name] = winning.proposed_value[field_name]

        return resolved_value
    
    def resolve_conflict(self, conflict_id: str, user_id: str):
        conflict = (self.db.query(ProjectConflict).options(selectinload(ProjectConflict.changes), selectinload(ProjectConflict.votes)).filter(ProjectConflict.id == conflict_id).first())
        if not conflict:
            self.db.close()
            raise HTTPException(status_code=404, detail="Conflict not found")

        # Forcing the resolution: the owner or an editor, not a viewer
        self._require_member(conflict.project_id, user_id, writer=True)

        if conflict.status == "resolved":
            self.db.close()
            raise HTTPException(status_code=409, detail="Conflict has already been resolved")

        conflict.status = "resolved"
        conflict.resolution_type = "merge"
        conflict.resolved_value = self._tally_conflict_votes(conflict)
        conflict.resolved_at = datetime.now()

        self.db.commit()
        content = {"transactionId": "1", "message": "Conflict resolved successfully","data": {"id": conflict.id, "projectId": conflict.project_id, "modelId": conflict.model_id, "entityType": conflict.entity_type, "entityId": conflict.entity_id, "entityName": conflict.entity_name, "conflictType": conflict.conflict_type, "status": conflict.status, "resolvedValue": conflict.resolved_value, "resolutionType": conflict.resolution_type, "resolvedAt": conflict.resolved_at.isoformat() if conflict.resolved_at else None}}
        self.db.close()
        return JSONResponse(content=content, status_code=200)
    
    def auto_resolve_expired_conflicts(self):
        now = datetime.now()
        expired = (self.db.query(ProjectConflict).options(selectinload(ProjectConflict.changes), selectinload(ProjectConflict.votes)).filter(ProjectConflict.status == "pending", ProjectConflict.expires_at <= now).all())

        resolved_count = 0
        for conflict in expired:
            conflict.status = "resolved"
            conflict.resolution_type = "auto_majority"
            conflict.resolved_value = self._tally_conflict_votes(conflict)
            conflict.resolved_at = now
            resolved_count += 1

        self.db.commit()
        self.db.close()
        return {"message": f"Auto-resolved {resolved_count} expired conflict(s)"}

