from datetime import datetime

from sqlalchemy import Column, Integer, String, Float, DateTime, ForeignKey, BigInteger
from sqlalchemy.orm import relationship

from database import Base


class Company(Base):
    __tablename__ = 'companies'
    __table_args__ = {'schema': 'shareholder'}

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(500), nullable=False, unique=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    uploads = relationship('Upload', back_populates='company', cascade='all, delete-orphan')


class Upload(Base):
    __tablename__ = 'uploads'
    __table_args__ = {'schema': 'shareholder'}

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey('shareholder.companies.id'), nullable=False)
    month = Column(Integer, nullable=False)
    year = Column(Integer, nullable=False)
    day = Column(Integer, nullable=False, default=1)
    original_filename = Column(String(500), nullable=False)
    file_path = Column(String(1000))
    parsed_status = Column(String(50), default='pending')
    row_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)

    company = relationship('Company', back_populates='uploads')
    holdings = relationship('Holding', back_populates='upload', cascade='all, delete-orphan')


class Shareholder(Base):
    __tablename__ = 'shareholders'
    __table_args__ = {'schema': 'shareholder'}

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(500), nullable=False)
    normalized_name = Column(String(500), nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    holdings = relationship('Holding', back_populates='shareholder')


class Holding(Base):
    __tablename__ = 'holdings'
    __table_args__ = {'schema': 'shareholder'}

    id = Column(Integer, primary_key=True, autoincrement=True)
    upload_id = Column(Integer, ForeignKey('shareholder.uploads.id'), nullable=False)
    shareholder_id = Column(Integer, ForeignKey('shareholder.shareholders.id'), nullable=False)
    num_shares = Column(BigInteger, default=0)
    percentage = Column(Float, default=0.0)
    raw_name = Column(String(500))
    category = Column(String(50))
    created_at = Column(DateTime, default=datetime.utcnow)

    upload = relationship('Upload', back_populates='holdings')
    shareholder = relationship('Shareholder', back_populates='holdings')
