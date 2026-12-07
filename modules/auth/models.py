from sqlalchemy import Column, Integer, Text, Boolean, DateTime
from database import Base


class User(Base):
    __tablename__ = 'users'
    __table_args__ = {'schema': 'universal'}

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(Text)
    email = Column(Text, unique=True, nullable=False)
    role = Column(Text)
    is_admin = Column(Boolean, default=False)
    access_shareholder = Column(Boolean, default=True)
    access_concall = Column(Boolean, default=True)
    access_ipo = Column(Boolean, default=True)
    access_reimbursement = Column(Boolean, default=True)
    access_reimbursement_admin = Column(Boolean, default=False)
    access_us_companies = Column(Boolean, default=True)
    access_delivery = Column(Boolean, default=True)
    access_delivery_admin = Column(Boolean, default=False)
    access_sector = Column(Boolean, default=True)
    created_at = Column(DateTime)
